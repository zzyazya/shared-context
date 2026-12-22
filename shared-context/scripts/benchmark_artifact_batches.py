"""Offline replay of artifact request sizes. Reads a registry snapshot and never contacts a model."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shared_context.central import artifact_registry
from shared_context.central.steward_llm import central_steward_messages, central_steward_response_schema
from shared_context.contracts.llm_transport import compact_json
from shared_context.contracts.structured_outputs import prepare_structured_chat_body, strict_response_format


def request_bytes(task, payload):
    body = prepare_structured_chat_body("https://api.deepseek.com", {
        "messages": central_steward_messages(task, payload),
        "response_format": strict_response_format(task, central_steward_response_schema(task, payload)),
    })
    return len(compact_json(body).encode("utf-8"))


def previous_candidates(registry, database, view):
    rows = database.execute(
        """SELECT canonical_view_id, canonical_resource_id, route_scope, manifest_json, view_revision
           FROM canonical_artifact_views WHERE lifecycle_status='active' AND visibility='project'
           AND governed_scope_ref=? AND canonical_view_id<>?
           ORDER BY updated_at DESC, canonical_view_id LIMIT 12""",
        (view["governed_scope_ref"], view["canonical_view_id"]),
    ).fetchall()
    result = []
    for row in rows:
        manifest = json.loads(row["manifest_json"])
        projection = registry.get_steward_projection(
            row["canonical_view_id"], source_view_revision=row["view_revision"]
        ) or {}
        result.append({
            "resource_id": row["canonical_view_id"], "canonical_resource_id": row["canonical_resource_id"],
            "route_scope": row["route_scope"], "resource_type": manifest.get("resource_type", "artifact"),
            "title": manifest.get("title", ""), "description": manifest.get("description") or manifest.get("summary", ""),
            "summary": projection.get("summary", ""), "tags": projection.get("tags", []),
            "intents": projection.get("intents", []),
        })
    return result


def replay(database, workspace, before, limit):
    with tempfile.TemporaryDirectory(prefix="artifact-cost-") as directory:
        registry = artifact_registry.CentralArtifactRegistry(Path(directory))
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(registry._connect()) as snapshot:
                source.backup(snapshot)
        with registry._transaction() as snapshot:
            snapshot.execute("UPDATE artifact_steward_jobs SET state='completed'")
            snapshot.execute(
                """UPDATE artifact_steward_jobs SET state='pending', attempts=0, retry_after_epoch=0,
                   lease_owner='', lease_expires_at=0 WHERE job_id IN (
                   SELECT job.job_id FROM artifact_steward_jobs job
                   JOIN canonical_artifact_views view ON job.canonical_view_id=view.canonical_view_id
                   WHERE view.visibility='project' AND view.lifecycle_status='active'
                     AND job.source_view_revision=view.view_revision AND view.route_scope='project_context_assets'
                     AND json_extract(job.input_manifest_json,'$.workspace_id')=?
                     AND julianday(job.created_at)<julianday(?) ORDER BY job.created_at, job.job_id LIMIT ?)""",
                (workspace, before, limit),
            )
        previous = []
        with closing(registry._connect()) as snapshot:
            jobs = snapshot.execute(
                "SELECT * FROM artifact_steward_jobs WHERE state='pending' ORDER BY created_at,job_id"
            ).fetchall()
            if not jobs:
                raise ValueError("no_matching_jobs")
            for index in range(0, len(jobs), 8):
                resources, related = [], {}
                for job in jobs[index:index + 8]:
                    view = snapshot.execute("SELECT * FROM canonical_artifact_views WHERE canonical_view_id=?",
                                            (job["canonical_view_id"],)).fetchone()
                    candidates = previous_candidates(registry, snapshot, view)
                    manifest = json.loads(job["input_manifest_json"])
                    single = registry._artifact_steward_payload(
                        job["canonical_view_id"], job["canonical_resource_id"],
                        job["source_view_revision"], manifest, candidates,
                    )
                    resource = single["resource"]
                    resource["manifest"] = manifest
                    resource.setdefault("description", manifest.get("description") or resource["content_index"]["summary"])
                    resources.append(resource)
                    for candidate in candidates:
                        related.setdefault(candidate["resource_id"], candidate)
                previous.append(request_bytes("classify_resources_batch", {
                    "resources": resources, "related_resources": list(related.values())[:24],
                    "engineering_boundaries": single["engineering_boundaries"],
                }) if len(resources) > 1 else request_bytes("classify_resource", single))

        sizes = []
        outcomes = Counter()

        def offline(task, payload):
            sizes.append(request_bytes(task, payload))
            resources = payload["resources"] if "resources" in payload else [payload["resource"]]
            decisions = [{
                "resource_id": item["resource_id"], "schema_version": "central_steward.v2",
                "summary": "离线验证", "tags": ["分类"], "intents": ["读取"], "examples": [],
                "view_route": "projects", "reason": "offline", "recommend_reason": "offline",
                "applicability": [], "anti_applicability": [], "risk_flags": [], "confidence": 0.9,
                "maintenance_actions": [], "duplicate_hint": {"resource_ids": [], "confidence": 0, "reason": ""},
            } for item in resources]
            if task == "classify_resource":
                decisions[0].pop("resource_id")
                return decisions[0]
            return {"decisions": decisions}

        with patch.object(artifact_registry, "central_steward_json", offline), patch.dict(
            os.environ, SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH="1"
        ):
            while claimed := registry.claim_steward_jobs("offline", limit=8, fill_remote_batch=True):
                done = registry.process_steward_job_batch(
                    [row["job_id"] for row in claimed], "offline", batch_limit=8
                )
                if len(done) != len(claimed) or any(row["state"] != "completed" for row in done):
                    raise ValueError("incomplete_offline_batch")
                outcomes.update(row["projection"]["source"] for row in done)
        if sum(outcomes.values()) != len(jobs):
            raise ValueError("incomplete_offline_replay")
        return {
            "documents": len(jobs), "fast_path": outcomes["deterministic_fast_path"],
            "before": {"requests": len(previous), "bytes": sum(previous)},
            "after": {"requests": len(sizes), "bytes": sum(sizes)},
            "input_bytes_saved_pct": round(100 * (1 - sum(sizes) / sum(previous)), 2),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--before", default=datetime.now().astimezone().isoformat())
    parser.add_argument("--limit", type=int, default=300)
    args = parser.parse_args()
    print(json.dumps(replay(args.database, args.workspace, args.before, max(1, args.limit)), indent=2))
