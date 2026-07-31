from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared_context.contracts import http_client


class _FakeSocket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)


class _ChunkedResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = iter(chunks)
        self.socket = _FakeSocket()
        self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=self.socket))
        self.read_sizes: list[int] = []

    def read1(self, size: int) -> bytes:
        self.read_sizes.append(size)
        return next(self._chunks)


def _monotonic(values: list[float]):
    iterator = iter(values)
    return lambda: next(iterator)


def test_read_json_response_enforces_total_deadline_between_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _ChunkedResponse([b'{"ok":', b'true}', b''])
    monkeypatch.setattr(http_client.time, "monotonic", _monotonic([0.2, 1.1]))

    with pytest.raises(TimeoutError, match="http_response_deadline_exceeded"):
        http_client.read_json_response(
            response,
            timeout_seconds=1.0,
            started_monotonic=0.0,
        )

    assert len(response.read_sizes) == 1
    assert response.socket.timeouts == pytest.approx([0.8])


def test_read_json_response_reapplies_remaining_socket_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _ChunkedResponse([b'{"ok":', b'true}', b''])
    monkeypatch.setattr(
        http_client.time,
        "monotonic",
        _monotonic([0.1, 0.35, 0.6, 0.65]),
    )

    result = http_client.read_json_response(
        response,
        timeout_seconds=1.0,
        started_monotonic=0.0,
    )

    assert result == {"ok": True}
    assert response.socket.timeouts == pytest.approx([0.9, 0.65, 0.4])


def test_read_json_response_requires_json_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _ChunkedResponse([b'[1, 2]', b''])
    monkeypatch.setattr(
        http_client.time,
        "monotonic",
        _monotonic([0.1, 0.2, 0.3]),
    )

    with pytest.raises(ValueError, match="http_response_json_object_required"):
        http_client.read_json_response(
            response,
            timeout_seconds=1.0,
            started_monotonic=0.0,
        )


def test_read_json_response_rejects_oversized_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _ChunkedResponse([b'{"too_long":true}'])
    monkeypatch.setattr(http_client.time, "monotonic", _monotonic([0.1]))

    with pytest.raises(ValueError, match="http_response_size_exceeded"):
        http_client.read_json_response(
            response,
            timeout_seconds=1.0,
            started_monotonic=0.0,
            max_bytes=8,
        )


def test_read_json_response_normalizes_socket_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TimeoutResponse(_ChunkedResponse):
        def read1(self, size: int) -> bytes:
            raise TimeoutError("timed out")

    response = _TimeoutResponse([])
    monkeypatch.setattr(http_client.time, "monotonic", _monotonic([0.1]))

    with pytest.raises(TimeoutError, match="http_response_deadline_exceeded"):
        http_client.read_json_response(
            response,
            timeout_seconds=1.0,
            started_monotonic=0.0,
        )


def test_post_json_clamps_connect_timeout_to_current_request_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[float] = []

    def fail_connect(_request, *, timeout: float):
        observed.append(timeout)
        raise TimeoutError("synthetic_connect_timeout")

    monkeypatch.setattr(http_client, "urlopen", fail_connect)
    budget = http_client.RequestBudget(
        100.25,
        monotonic=lambda: 100.0,
    )

    with pytest.raises(TimeoutError, match="synthetic_connect_timeout"):
        with http_client.request_budget_scope(budget):
            http_client.post_json(
                "http://127.0.0.1:1/test",
                {"ok": True},
                timeout=10.0,
            )

    assert observed == pytest.approx([0.25])
