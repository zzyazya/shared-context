from __future__ import annotations

from typing import Any

from shared_context.contracts.config import owner_advertise_host, public_config


def test_owner_advertise_host_uses_loopback_for_loopback_central() -> None:
    assert owner_advertise_host({"owner_endpoint": {"advertise_host": "auto"}}, "http://127.0.0.1:8766") == "127.0.0.1"


def test_owner_advertise_host_prefers_routed_lan_ip(monkeypatch) -> None:
    class FakeSocket:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.connected_to: tuple[str, int] | None = None

        def connect(self, target: tuple[str, int]) -> None:
            self.connected_to = target

        def getsockname(self) -> tuple[str, int]:
            return ("10.3.151.50", 54321)

        def close(self) -> None:
            pass

    from shared_context.contracts import config

    monkeypatch.setattr(config.socket, "socket", lambda *_args, **_kwargs: FakeSocket())

    assert owner_advertise_host({"owner_endpoint": {"advertise_host": "auto"}}, "http://10.3.151.53:8766") == "10.3.151.50"


def test_owner_advertise_host_allows_explicit_host() -> None:
    assert (
        owner_advertise_host({"owner_endpoint": {"advertise_host": "10.1.2.3"}}, "http://10.3.151.53:8766")
        == "10.1.2.3"
    )


def test_public_config_redacts_endpoint_secret_and_enrollment_credential() -> None:
    assert public_config(
        {
            "central": {"token": "broker-secret"},
            "owner_endpoint": {
                "token": "endpoint-secret",
                "enrollment_credential": "one-time-secret",
            },
        }
    ) == {
        "central": {"token": "***"},
        "owner_endpoint": {
            "token": "***",
            "enrollment_credential": "***",
        },
    }
