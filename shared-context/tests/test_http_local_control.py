from __future__ import annotations

from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shared_context.contracts.http_server import JsonHandler, is_server_local_address
from shared_context.contracts.service_control import CONTROL_SHUTDOWN_PATH


@pytest.mark.parametrize(
    ("peer", "local", "expected"),
    [
        ("127.0.0.1", "127.0.0.1", True),
        ("::1", "::1", True),
        ("10.2.3.4", "10.2.3.4", True),
        ("::ffff:10.2.3.4", "10.2.3.4", True),
        ("fe80::1%7", "fe80::1%7", True),
        ("10.2.3.5", "10.2.3.4", False),
        ("192.168.1.5", "0.0.0.0", False),
        ("invalid", "127.0.0.1", False),
    ],
)
def test_control_source_address_normalization(
    peer: str, local: str, expected: bool
) -> None:
    assert is_server_local_address(peer, local) is expected


def test_control_guard_uses_socket_peer_and_rejects_before_dispatch() -> None:
    handler = object.__new__(JsonHandler)
    handler.server = SimpleNamespace(
        auth_manager=SimpleNamespace(verify_header=lambda _header: True),
        local_only_paths=frozenset({CONTROL_SHUTDOWN_PATH}),
    )
    handler.path = CONTROL_SHUTDOWN_PATH
    handler.client_address = ("10.2.3.5", 12345)
    handler.connection = SimpleNamespace(getsockname=lambda: ("10.2.3.4", 8766))
    handler.headers = {"Authorization": "Bearer test", "X-Forwarded-For": "127.0.0.1"}
    handler._send = Mock()
    handler._read_json = Mock()
    callback = Mock()

    handler._handle(callback)

    handler._send.assert_called_once_with(
        {"status": "forbidden", "reason": "server_local_control_required"},
        HTTPStatus.FORBIDDEN,
    )
    handler._read_json.assert_not_called()
    callback.assert_not_called()
