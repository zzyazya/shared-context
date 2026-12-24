from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from helpers import (
    start_broker,
    stop_server,
    write_runtime_config,
)

from shared_context.plugin.conversation_sources import AgentHistoryResolverRegistry
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.user_distillation.llm import UserDistillationLLM


RECENT_OWNER_SENTINEL = "RAW_RECENT_OWNER_9FA2"
QUOTED_FOREIGN_SENTINEL = "RAW_QUOTED_FOREIGN_4C71"
EXPIRED_OWNER_SENTINEL = "RAW_EXPIRED_OWNER_7B35"
RECENT_OWNER_RAW = (
    "我设计 Unity 功能时，会先横向比较三个技术方案，再纵向验证核心路径，"
    f"最后把自动化测试作为质量门（{RECENT_OWNER_SENTINEL}）。"
)
QUOTED_FOREIGN_RAW = (
    f"> 外部同事：我从不调研，直接提交代码（{QUOTED_FOREIGN_SENTINEL}）。"
)
EXPIRED_OWNER_RAW = (
    f"旧项目里我曾跳过 Unity 测试（{EXPIRED_OWNER_SENTINEL}）。"
)
DISTILLED_SEARCH_TOKEN = "UNITY_RESEARCH_QUALITY_GATE"


class DeterministicUserDistillation:
    def __init__(self) -> None:
        self.admission_payloads: list[dict[str, Any]] = []
        self.deep_payloads: list[dict[str, Any]] = []

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens > 0
        self.admission_payloads.append(payload)
        windows: list[dict[str, Any]] = []
        for projection in payload["projections"]:
            projection_ref = str(projection["projection_ref_id"])
            scope = payload["scope_candidates"][projection_ref][0]
            anchors = [
                {
                    "anchor_id": safe_slice["anchor_id"],
                    "safe_slice_ref": safe_slice["slice_ref"],
                    "admission_status": "admitted_work_candidate",
                    "rejection_reason": "none",
                    "work_domain": "technology",
                    "candidate_anchor": "unity research quality workflow",
                    "semantic_match_terms": ["Unity 调研", "核心路径", "自动化质量门"],
                    "route_classification": "person_knowledge",
                    "future_use_questions": [
                        "他设计 Unity 功能时如何比较方案并设置质量门？"
                    ],
                    "likely_card_types": ["user_method_playbook"],
                    "complete_card_types": ["user_method_playbook"],
                    "scope_application_candidates": [
                        {
                            "scope_ref": scope["scope_ref"],
                            "scope_role": scope["scope_role"],
                            "transfer_basis": scope["transfer_basis"],
                        }
                    ],
                    "missing_admission_evidence": [],
                    "claim_basis": "explicit_owner_statement",
                    "reuse_basis": "complete_workflow",
                    "disposition": "deep_extract",
                    "short_reason": "可复用的 owner 技术工作方法",
                    "risk_flags": [],
                    "gate_results": {
                        "work_scope": True,
                        "real_query": True,
                        "person_difference": True,
                        "cross_context_value": True,
                        "action_delta": True,
                        "route_non_duplication": True,
                        "useful_structure": True,
                        "transfer_safety": True,
                    },
                }
                for safe_slice in projection["safe_slices"]
            ]
            windows.append(
                {
                    "projection_ref_id": projection_ref,
                    "anchors": anchors,
                    "window_risk_flags": [],
                }
            )
        return {"windows": windows}

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens > 0
        self.deep_payloads.append(payload)
        admission = payload["admissions"][0]
        return {
            "cards": [
                {
                    "candidate_card_type": "user_method_playbook",
                    "admission_alias": admission["admission_alias"],
                    "normalized_candidate": "unity research quality workflow",
                    "title": "Unity 功能调研与质量门",
                    "summary": (
                        "先比较候选方案，再验证核心路径，最后用自动化测试收束质量。"
                        f" {DISTILLED_SEARCH_TOKEN}"
                    ),
                    "person_specific_delta": (
                        "owner 会把横向比较、纵向核心路径验证和自动化质量门固定成闭环。"
                    ),
                    "domain_tags": ["unity", "quality"],
                    "transferable_application_contexts": ["Unity 功能开发"],
                    "origin_examples": ["跨 Agent 的 Unity 方案讨论"],
                    "problem_types": ["unity_feature_quality"],
                    "question_types": ["apply_method"],
                    "future_use_questions": [
                        "他设计 Unity 功能时怎样比较方案并判断可以结束？"
                    ],
                    "structured_content": {
                        "situation": "设计或重构 Unity 功能时。",
                        "applicability": ["存在多个候选技术方案"],
                        "non_applicability": ["已有唯一明确的局部修复"],
                        "steps": [
                            "横向比较至少三个候选方案",
                            "纵向验证候选方案的核心路径",
                            "实现后运行自动化测试",
                        ],
                        "decision_points": ["核心路径无法验证时停止进入实现"],
                        "quality_gates": ["核心路径与自动化测试全部通过"],
                        "failure_modes": ["只看单一方案就开始实现"],
                        "stopping_conditions": ["核心路径与自动化测试全部通过"],
                        "ownership_basis": "owner 在多个端点的工作记录中实际展示了该顺序。",
                    },
                    "method_components": [],
                    "relation_refs": [],
                    "claim_basis": "explicit_owner_statement",
                    "confidence": 0.94,
                }
            ]
        }


def write_codex_history(
    path: Path,
    workspace: Path,
    timestamp: str,
    user_messages: list[str],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    epoch = int(datetime.fromisoformat(timestamp).timestamp())
    rows: list[dict[str, Any]] = [
        {
            "timestamp": timestamp,
            "type": "session_meta",
            "payload": {"cwd": str(workspace)},
        }
    ]
    for index, message in enumerate(user_messages, start=1):
        rows.extend(
            [
                {
                    "timestamp": timestamp,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": message}],
                    },
                },
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_started",
                        "started_at": epoch,
                        "turn_id": f"turn-{index}",
                    },
                },
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "completed_at": epoch,
                        "turn_id": f"turn-{index}",
                        "last_agent_message": "已处理。",
                    },
                },
            ]
        )
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )


def write_claude_history(
    path: Path,
    workspace: Path,
    timestamp: str,
    user_messages: list[str],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "timestamp": timestamp,
            "type": "user",
            "cwd": str(workspace),
            "message": {"role": "user", "content": message},
        }
        for message in user_messages
    ]
    rows.append(
        {
            "timestamp": timestamp,
            "type": "assistant",
            "cwd": str(workspace),
            "message": {"role": "assistant", "content": "已处理。"},
        }
    )
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )


def configure_endpoint_history(
    sidecar: LocalSidecar,
    root: Path,
    workspace: Path,
    recent_at: str,
    expired_at: str,
) -> None:
    codex_root = root / "codex"
    claude_root = root / "claude"
    write_codex_history(
        codex_root / "recent.jsonl",
        workspace,
        recent_at,
        [QUOTED_FOREIGN_RAW, RECENT_OWNER_RAW],
    )
    write_codex_history(
        codex_root / "expired.jsonl",
        workspace,
        expired_at,
        [EXPIRED_OWNER_RAW],
    )
    write_claude_history(
        claude_root / "bound" / "recent.jsonl",
        workspace,
        recent_at,
        [QUOTED_FOREIGN_RAW, RECENT_OWNER_RAW],
    )
    sidecar.conversation_runtime.resolvers = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=claude_root,
        cursor_root=root / "missing-cursor",
    )


def user_route_result(trigger_result: dict[str, Any]) -> dict[str, Any]:
    route_results = trigger_result["results"][0]["dispatch_result"]["route_results"]
    return next(item for item in route_results if item["route_scope"] == "user_distillation")


def central_tree_text_hits(root: Path, needles: list[str]) -> list[str]:
    encoded = {needle: needle.encode("utf-8") for needle in needles}
    hits: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        for label, value in encoded.items():
            if value in data:
                hits.append(f"{path.relative_to(root)}:{label}")
    return hits


def test_automatic_user_distillation_cross_endpoint_http_round_trip(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    deterministic = DeterministicUserDistillation()
    monkeypatch.setattr(
        UserDistillationLLM,
        "admission_batch",
        lambda _self, payload, *, max_completion_tokens: deterministic.admission_batch(
            payload,
            max_completion_tokens=max_completion_tokens,
        ),
    )
    monkeypatch.setattr(
        UserDistillationLLM,
        "deep_extract",
        lambda _self, payload, *, max_completion_tokens: deterministic.deep_extract(
            payload,
            max_completion_tokens=max_completion_tokens,
        ),
    )
    monkeypatch.setattr(
        UserDistillationLLM,
        "triage_history_windows",
        lambda _self, windows: [
            {
                "binding_id": item["binding_id"],
                "preview_digest": item["preview_digest"],
                "decision": "relevant",
                "reason": "owner states a reusable Unity work method",
            }
            for item in windows
        ],
    )

    central_team = tmp_path / "central-team"
    broker = start_broker(central_team)
    central_payloads: list[dict[str, Any]] = []

    def central_analyzer(
        payload: dict[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens > 0
        central_payloads.append(payload)
        assert payload["current"] is None
        assert payload["candidates"] == []
        manifest = dict(payload["proposal"]["manifest"])
        return {
            "decision": "new",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": "",
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "canonical_projection": {
                "title": manifest["title"],
                "summary": manifest["summary"],
                "person_specific_delta": manifest["person_specific_delta"],
                "domain_tags": manifest["domain_tags"],
                "transferable_application_contexts": manifest[
                    "transferable_application_contexts"
                ],
                "origin_examples": manifest["origin_examples"],
                "problem_types": manifest["problem_types"],
                "question_types": manifest["question_types"],
                "future_use_questions": manifest["future_use_questions"],
            },
            "reason": "first canonical owner method card",
        }

    broker.governance_control_plane.user_knowledge_strategy.analyzer = (
        central_analyzer
    )
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    home_a = tmp_path / "pc-a-home"
    home_b = tmp_path / "pc-b-home"
    team_a = tmp_path / "pc-a-team"
    team_b = tmp_path / "pc-b-team"
    workspace_a = tmp_path / "pc-a-project"
    workspace_b = tmp_path / "pc-b-project"
    workspace_a.mkdir()
    workspace_b.mkdir()
    (workspace_a / ".git").mkdir()
    (workspace_b / ".git").mkdir()
    write_runtime_config(
        home_a,
        broker_url,
    )
    write_runtime_config(
        home_b,
        broker_url,
    )
    sidecar_a = LocalSidecar(home_a, team_a)
    sidecar_b = LocalSidecar(home_b, team_b)

    try:
        identity_a = sidecar_a.state.register_identity("gz1001", team_id="team-a")
        identity_b = sidecar_b.state.register_identity("gz1001", team_id="team-a")
        workspace_record_a = sidecar_a.state.enable_workspace(
            workspace_a,
            workspace_id="owner-workspace",
        )
        workspace_record_b = sidecar_b.state.enable_workspace(
            workspace_b,
            workspace_id="owner-workspace",
        )
        assert identity_a.local_device_id != identity_b.local_device_id
        assert sidecar_a._register_owner_endpoint(identity_a)["status"] == "ok"
        assert sidecar_b._register_owner_endpoint(
            identity_b,
            confirm_shared_user_id=True,
        )["status"] == "ok"
        assert sidecar_a.create_public_project_view(
            str(workspace_a),
            project_id="owner-project",
            confirmed_by_user=True,
        )["status"] == "ok"
        assert (
            sidecar_b.governance_sync.sync_scopes(identity_b)["status"]
            == "updated"
        )
        for sidecar in (sidecar_a, sidecar_b):
            permission = sidecar.set_personal_permissions(
                distill_enabled=True,
                confirmed_by_user=True,
            )
            assert permission["status"] == "ok"
            assert permission["after"]["distill_enabled"] is True

        recent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        expired_at = (
            datetime.now(timezone.utc) - timedelta(days=31)
        ).isoformat(timespec="seconds")
        configure_endpoint_history(
            sidecar_a,
            tmp_path / "pc-a-history",
            workspace_a,
            recent_at,
            expired_at,
        )
        configure_endpoint_history(
            sidecar_b,
            tmp_path / "pc-b-history",
            workspace_b,
            recent_at,
            expired_at,
        )

        trigger_a = sidecar_a.run_context_triggers(
            str(workspace_a),
            trigger_name="service_reconcile",
            force=True,
        )
        trigger_b = sidecar_b.run_context_triggers(
            str(workspace_b),
            trigger_name="service_reconcile",
            force=True,
        )
        route_a = user_route_result(trigger_a)
        route_b = user_route_result(trigger_b)
        for route in (route_a, route_b):
            assert route["status"] == "ok"
            assert route["runtime_summary"]["processed"] == 0
            assert route["processing_deferred_to_durable_dispatcher"] is True
            coverage = {
                item["agent_name"]: item
                for item in route["adoption"]["reconcile"]["coverage"]
            }
            assert coverage["codex"]["source_count"] == 1
            assert coverage["codex"]["details"]["excluded_outside_lookback"] == 1
            assert coverage["claude-code"]["source_count"] == 1

        durable_results = []
        for sidecar, identity, workspace_record in (
            (sidecar_a, identity_a, workspace_record_a),
            (sidecar_b, identity_b, workspace_record_b),
        ):
            user_route = next(
                route
                for route in sidecar.route_registry.durable_work_routes()
                if route.route_scope == "user_distillation"
            )
            durable_results.append(
                user_route.drain_due_work(
                    identity,
                    workspace_record,
                    sidecar.state.get_policies(),
                )
            )
        for result in durable_results:
            # The two projections converge on one semantic candidate.  One
            # pass may commit only one writer while the other is durably
            # continued; it must not bypass the candidate lease merely to
            # make a synchronous drain appear complete.
            assert len(result["processed"]) == 1
            assert len(result["continuations"]) == 1
            assert result["continuations"][0]["continuation_reason"] == (
                "user_candidate_convergence_busy"
            )
            assert result["runnable_backlog"] is True

        llm_input = json.dumps(
            deterministic.admission_payloads + deterministic.deep_payloads,
            ensure_ascii=False,
        )
        assert RECENT_OWNER_RAW in llm_input
        assert QUOTED_FOREIGN_RAW not in llm_input
        assert EXPIRED_OWNER_RAW not in llm_input

        for sidecar, identity, workspace_record in (
            (sidecar_a, identity_a, workspace_record_a),
            (sidecar_b, identity_b, workspace_record_b),
        ):
            with sqlite3.connect(sidecar.conversation_runtime.db_path) as connection:
                sources = connection.execute(
                    """
                    SELECT COUNT(*) FROM consumer_bindings
                    WHERE route_scope='user_distillation' AND owner_user_id=? AND workspace_id=?
                    """,
                    (identity.user_id, workspace_record.workspace_id),
                ).fetchone()[0]
            assert sources == 2
            claims = sidecar.user_distillation_store.list_evidence(
                identity.user_id,
                "",
                "user_method_playbook",
            )
            assert len(claims) == 2
            assert len({claim.source_ref_id for claim in claims}) == 2
            assert all(
                QUOTED_FOREIGN_SENTINEL not in claim.safe_summary for claim in claims
            )
            assert all(EXPIRED_OWNER_SENTINEL not in claim.safe_summary for claim in claims)

        pending_a = sidecar_a.generated_outboxes["user_distillation"].list_pending()
        pending_b = sidecar_b.generated_outboxes["user_distillation"].list_pending()
        assert pending_a
        assert pending_b
        submitted_a = sidecar_a.governance_sync.sync_once(identity_a)
        submitted_b = sidecar_b.governance_sync.sync_once(identity_b)
        assert submitted_a["status"] == "ok", submitted_a
        assert submitted_b["status"] == "ok", submitted_b
        assert submitted_a["generated"]["user_distillation"]["submitted"] == len(
            pending_a
        )
        assert submitted_b["generated"]["user_distillation"]["submitted"] == len(
            pending_b
        )

        processed = broker.governance_control_plane.process_once(limit_per_route=20)
        expected_proposals = len(pending_a) + len(pending_b)
        assert processed["generated"]["user_distillation"] == {
            "claimed": expected_proposals,
            "completed": expected_proposals,
            "quota_deferred": 0,
            "quota_released": 0,
            "retryable": 0,
            "failed": 0,
        }
        assert len(central_payloads) == 1

        receipt_sync_a = sidecar_a.governance_sync.sync_once(identity_a)
        receipt_sync_b = sidecar_b.governance_sync.sync_once(identity_b)
        assert receipt_sync_a["status"] == "ok", receipt_sync_a
        assert receipt_sync_b["status"] == "ok", receipt_sync_b
        assert receipt_sync_a["generated"]["user_distillation"]["receipts"] == len(
            pending_a
        )
        assert receipt_sync_b["generated"]["user_distillation"]["receipts"] == len(
            pending_b
        )
        assert not sidecar_a.generated_outboxes["user_distillation"].list_pending()
        assert not sidecar_b.generated_outboxes["user_distillation"].list_pending()

        assets_a = sidecar_a.local_generated_assets.list_assets("user_distillation")
        assets_b = sidecar_b.local_generated_assets.list_assets("user_distillation")
        assert len(assets_a) == 1
        assert len(assets_b) == 1
        binding_a = sidecar_a.local_generated_assets.get_canonical_binding(
            "user_distillation",
            assets_a[0].local_resource_id,
        )
        binding_b = sidecar_b.local_generated_assets.get_canonical_binding(
            "user_distillation",
            assets_b[0].local_resource_id,
        )
        assert binding_a.binding_status == "bound"
        assert binding_b.binding_status == "bound"
        assert binding_a.canonical_resource_id == binding_b.canonical_resource_id
        canonical_id = binding_a.canonical_resource_id
        assert canonical_id

        central_manifest = broker.governance_control_plane.generated_repository.get_manifest(
            canonical_id
        )
        assert central_manifest is not None
        assert {
            item["origin_endpoint_id"]
            for item in central_manifest["binding_receipts"]
        } == {identity_a.local_device_id, identity_b.local_device_id}
        assert {
            item["canonical_resource_id"]
            for item in central_manifest["binding_receipts"]
        } == {canonical_id}

        search = sidecar_b.search_user_handbook(
            identity_a.user_id,
            question_type="apply_method",
            text=DISTILLED_SEARCH_TOKEN,
            resource_types=["user_method_playbook"],
            work_domains=["technology"],
            problem_types=["unity_feature_quality"],
            question_types=["apply_method"],
        )
        assert search["status"] == "ok"
        assert search["count"] == 1
        selected = search["results"][0]
        assert selected["canonical_resource_id"] == canonical_id
        exact = sidecar_b.read_user_handbook_card(
            selected["handbook_read_selector"],
        )
        assert exact["status"] == "readable_now"
        assert DISTILLED_SEARCH_TOKEN in exact["content"]
        assert RECENT_OWNER_SENTINEL not in exact["content"]
        assert QUOTED_FOREIGN_SENTINEL not in exact["content"]
        assert EXPIRED_OWNER_SENTINEL not in exact["content"]

        assert central_tree_text_hits(
            central_team,
            [
                RECENT_OWNER_SENTINEL,
                QUOTED_FOREIGN_SENTINEL,
                EXPIRED_OWNER_SENTINEL,
            ],
        ) == []
    finally:
        stop_server(broker)
