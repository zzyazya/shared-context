from __future__ import annotations

from pathlib import Path

from shared_context.plugin.route_semantic_leases import (
    ROUTE_SEMANTIC_LEASES_SCHEMA_VERSION,
    RouteSemanticLeaseStore,
)


def test_semantic_lease_is_owner_object_scoped_not_source_workspace_scoped(
    tmp_path: Path,
) -> None:
    store = RouteSemanticLeaseStore(tmp_path)
    first = store.claim(
        route_scope="user_distillation",
        owner_user_id="gz1270",
        semantic_keys=["candidate:shared-method"],
        lease_owner="workspace-a-worker",
        now_epoch=100,
    )
    contender = RouteSemanticLeaseStore(tmp_path)

    assert first is not None
    assert contender.claim(
        route_scope="user_distillation",
        owner_user_id="gz1270",
        semantic_keys=["candidate:shared-method"],
        lease_owner="workspace-b-worker",
        now_epoch=101,
    ) is None
    assert store.release(first) is True
    assert contender.claim(
        route_scope="user_distillation",
        owner_user_id="gz1270",
        semantic_keys=["candidate:shared-method"],
        lease_owner="workspace-b-worker",
        now_epoch=102,
    ) is not None


def test_semantic_multi_key_claim_is_atomic_and_stale_owner_is_fenced(
    tmp_path: Path,
) -> None:
    first_store = RouteSemanticLeaseStore(tmp_path)
    second_store = RouteSemanticLeaseStore(tmp_path)
    first = first_store.claim(
        route_scope="design_thinking",
        owner_user_id="gz1270",
        semantic_keys=["object:a", "object:b"],
        lease_owner="first",
        lease_seconds=60,
        now_epoch=100,
    )

    assert first is not None
    assert second_store.claim(
        route_scope="design_thinking",
        owner_user_id="gz1270",
        semantic_keys=["object:b", "object:c"],
        lease_owner="contender",
        lease_seconds=60,
        now_epoch=101,
    ) is None
    takeover = second_store.claim(
        route_scope="design_thinking",
        owner_user_id="gz1270",
        semantic_keys=["object:b", "object:c"],
        lease_owner="takeover",
        lease_seconds=60,
        now_epoch=161,
    )
    assert takeover is not None
    assert first_store.renew(first, now_epoch=161) is False
    assert first_store.release(first) is False
    second_store.assert_owned(takeover, now_epoch=161)


def test_semantic_lease_clean_cutover_schema_is_v2() -> None:
    assert ROUTE_SEMANTIC_LEASES_SCHEMA_VERSION == (
        "route_semantic_leases.v2"
    )
