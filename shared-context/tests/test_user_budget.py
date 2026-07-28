from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from shared_context.central.steward_llm import (
    central_steward_input_upper_bound,
    central_steward_json,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.user_distillation.llm import UserDistillationLLM
from shared_context.plugin.user_distillation.storage import (
    UserDistillationBudgetExceeded,
    UserDistillationStore,
)


class JsonLLMResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> "JsonLLMResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")

    def read1(self, _size: int) -> bytes:
        if getattr(self, "_consumed", False):
            return b""
        self._consumed = True
        return self.read()


def test_admission_shard_effects_are_queryable_by_every_bound_processing_unit(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    store.begin_processing_unit(
        "processing-a",
        owner_user_id="gz1001",
        projection_digest="projection-a",
    )
    store.begin_processing_unit(
        "processing-b",
        owner_user_id="gz1001",
        projection_digest="projection-b",
    )
    store.record_llm_effect(
        operation_key="admission-pack-a-b",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="reservation-a-b",
        input_tokens=100,
        output_tokens=50,
        result={"decisions": []},
        processing_unit_ids=["processing-a", "processing-b"],
    )

    effects_a = store.list_llm_effects_for_processing_unit(
        "processing-a",
        owner_user_id="gz1001",
        operation="admission_batch",
    )
    effects_b = store.list_llm_effects_for_processing_unit(
        "processing-b",
        owner_user_id="gz1001",
        operation="admission_batch",
    )
    assert [item["operation_key"] for item in effects_a] == [
        "admission-pack-a-b"
    ]
    assert effects_b == effects_a
    assert store.list_llm_effect_processing_units(
        "admission-pack-a-b",
        owner_user_id="gz1001",
    ) == [
        {
            "processing_unit_id": "processing-a",
            "projection_digest": "projection-a",
            "stage": "started",
        },
        {
            "processing_unit_id": "processing-b",
            "projection_digest": "projection-b",
            "stage": "started",
        },
    ]


def test_local_owner_budget_charges_actual_usage_and_releases_unsent_reservation(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    limits = {
        "budget_enabled": True,
        "max_calls_per_day": 2,
        "max_input_tokens_per_day": 100,
        "max_output_tokens_per_day": 100,
        "max_calls_per_cycle": 10,
        "max_input_tokens_per_cycle": 1_000,
        "max_output_tokens_per_cycle": 1_000,
    }
    store.reserve_budget("gz1001", "triage", "first", "cycle-a", 80, 80, **limits)
    store.mark_budget_inflight("first")
    store.settle_budget("first", 10, 10, state="settled")

    # The unused 70/70 reservation is returned after settlement.
    store.reserve_budget("gz1001", "deep", "second", "cycle-b", 80, 80, **limits)
    store.settle_budget("second", 0, 0, state="cancelled")

    # A reservation cancelled before dispatch consumes neither calls nor tokens.
    store.reserve_budget("gz1001", "deep", "third", "cycle-c", 80, 80, **limits)
    with pytest.raises(UserDistillationBudgetExceeded):
        store.reserve_budget("gz1001", "deep", "fourth", "cycle-d", 1, 1, **limits)


def test_unknown_local_llm_attempt_is_charged_at_reserved_limit(tmp_path: Path) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    limits = {
        "budget_enabled": True,
        "max_calls_per_day": 2,
        "max_input_tokens_per_day": 100,
        "max_output_tokens_per_day": 100,
        "max_calls_per_cycle": 10,
        "max_input_tokens_per_cycle": 1_000,
        "max_output_tokens_per_cycle": 1_000,
    }
    store.reserve_budget("gz1001", "triage", "unknown", "cycle-a", 80, 80, **limits)
    store.mark_budget_inflight("unknown")
    store.settle_budget("unknown", 1, 1, state="unknown")

    with pytest.raises(UserDistillationBudgetExceeded):
        store.reserve_budget("gz1001", "deep", "blocked", "cycle-b", 21, 21, **limits)


def test_local_user_budget_unlimited_mode_keeps_reservations(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    limits = {
        "budget_enabled": False,
        "max_calls_per_day": 1,
        "max_input_tokens_per_day": 1,
        "max_output_tokens_per_day": 1,
        "max_calls_per_cycle": 1,
        "max_input_tokens_per_cycle": 1,
        "max_output_tokens_per_cycle": 1,
    }
    for index in range(20):
        reservation = store.reserve_budget(
            "gz1001",
            "triage",
            f"unlimited-{index}",
            "same-cycle",
            100,
            100,
            **limits,
        )
        assert reservation["state"] == "reserved"


def test_local_cycle_budget_enforces_operation_calls_and_shared_tokens(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    limits = {
        "budget_enabled": True,
        "max_calls_per_day": 20,
        "max_input_tokens_per_day": 10_000,
        "max_output_tokens_per_day": 10_000,
        "max_calls_per_cycle": 2,
        "max_input_tokens_per_cycle": 100,
        "max_output_tokens_per_cycle": 100,
    }
    store.reserve_budget(
        "gz1001",
        "deep_extraction",
        "cycle-deep-a",
        "bounded-cycle",
        30,
        30,
        **limits,
    )
    store.reserve_budget(
        "gz1001",
        "deep_extraction",
        "cycle-deep-b",
        "bounded-cycle",
        30,
        30,
        **limits,
    )
    with pytest.raises(
        UserDistillationBudgetExceeded,
        match="user_distillation_cycle_budget_exhausted",
    ):
        store.reserve_budget(
            "gz1001",
            "deep_extraction",
            "cycle-deep-c",
            "bounded-cycle",
            1,
            1,
            **limits,
        )
    with pytest.raises(
        UserDistillationBudgetExceeded,
        match="user_distillation_cycle_budget_exhausted",
    ):
        store.reserve_budget(
            "gz1001",
            "admission_batch",
            "cycle-shared-token-overflow",
            "bounded-cycle",
            41,
            1,
            **limits,
        )

    # A distinct durable cycle receives a fresh bounded slice.
    store.reserve_budget(
        "gz1001",
        "deep_extraction",
        "next-cycle-deep",
        "next-cycle",
        100,
        100,
        **limits,
    )


def test_local_user_llm_sends_exact_reserved_output_limit_to_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "plugin-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", "https://plugin.test/api")
    captured: dict[str, Any] = {}

    def urlopen(req: Any, timeout: float) -> JsonLLMResponse:
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return JsonLLMResponse(
            {
                "choices": [
                    {"message": {"content": json.dumps({"windows": []})}}
                ]
            }
        )

    monkeypatch.setattr(
        "shared_context.plugin.user_distillation.llm.request.urlopen",
        urlopen,
    )
    result = UserDistillationLLM().admission_batch(
        {"operation_id": "reservation-exact-limit"},
        max_completion_tokens=731,
    )

    assert result == {"windows": []}
    assert captured["body"]["max_completion_tokens"] == 731
    assert captured["body"]["temperature"] == 0.0
    assert captured["body"]["response_format"]["type"] == "json_schema"
    assert captured["body"]["response_format"]["json_schema"]["strict"] is True


def test_central_steward_sends_explicit_user_budget_limit_to_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "central-key")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT", "https://central.test/api")
    captured: dict[str, Any] = {}

    def urlopen(req: Any, timeout: float) -> JsonLLMResponse:
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return JsonLLMResponse(
            {
                "choices": [
                    {"message": {"content": json.dumps({"decision": "new"})}}
                ]
            }
        )

    monkeypatch.setattr(
        "shared_context.central.steward_llm.request.urlopen",
        urlopen,
    )
    task = "user_knowledge_canonical_maintenance.v1"
    payload = {"proposal": {"summary": "中文预算也必须包含固定提示词"}}
    result = central_steward_json(
        task,
        payload,
        max_completion_tokens=2_000,
    )

    assert result == {"decision": "new"}
    assert captured["body"]["max_completion_tokens"] == 2_000
    serialized_contract = json.dumps(
        {
            "messages": captured["body"]["messages"],
            "response_format": captured["body"]["response_format"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    assert central_steward_input_upper_bound(task, payload) == len(
        serialized_contract
    )
    assert captured["body"]["response_format"]["type"] == "json_schema"
    assert captured["body"]["response_format"]["json_schema"]["strict"] is True
    assert len(serialized_contract) > len(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )
