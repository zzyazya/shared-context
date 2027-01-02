from __future__ import annotations

from types import SimpleNamespace
import socket
import ssl

import pytest

from shared_context.contracts import http_client


@pytest.mark.parametrize("ipv4_fails", [False, True])
def test_service_connections_prefer_ipv4_and_keep_ipv6_fallback(monkeypatch, ipv4_fails):
    addresses = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 8766, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8766)),
    ]
    monkeypatch.setattr(http_client.socket, "getaddrinfo", lambda *_args: list(addresses))
    attempts = []
    closed = []

    class Connection:
        def __init__(self, family, *_args):
            self.family = family

        def settimeout(self, value):
            assert 0 < value <= 3

        def connect(self, _target):
            attempts.append(self.family)
            if self.family == socket.AF_INET and ipv4_fails:
                raise ConnectionRefusedError()

        def close(self):
            closed.append(self.family)

    monkeypatch.setattr(http_client.socket, "socket", Connection)
    result = http_client._create_service_connection(("host.example.test", 8766), 3)
    assert result.family == (socket.AF_INET6 if ipv4_fails else socket.AF_INET)
    assert attempts == ([socket.AF_INET, socket.AF_INET6] if ipv4_fails else [socket.AF_INET])
    assert closed == ([socket.AF_INET] if ipv4_fails else [])


def test_service_connection_deadline_is_shared_across_addresses(monkeypatch):
    monkeypatch.setattr(http_client.socket, "getaddrinfo", lambda *_args: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8766)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 8766, 0, 0)),
    ])
    clock = iter([0.0, 0.1, 2.0])
    monkeypatch.setattr(http_client.time, "monotonic", lambda: next(clock))
    closed = []

    class Connection:
        def __init__(self, *_args):
            pass

        def settimeout(self, _value):
            pass

        def connect(self, _target):
            raise TimeoutError("first address timed out")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(http_client.socket, "socket", Connection)
    with pytest.raises(TimeoutError, match="http_connect_deadline_exceeded"):
        http_client._create_service_connection(("host.example.test", 8766), 1)
    assert closed == [True]


def test_service_https_preserves_host_and_certificate_verification():
    connection = http_client._ServiceHTTPSConnection("service.example.test", timeout=1)
    assert connection.host == "service.example.test"
    assert connection._context.check_hostname is True
    assert connection._context.verify_mode == ssl.CERT_REQUIRED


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


def test_dns_fallback_persists_last_known_ip_and_survives_nxdomain(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    cache_file = tmp_path / "dns-fallback-cache.json"
    http_client.configure_dns_fallback_cache(cache_file, clear_memory=True)

    seen_hosts: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_hosts.append(str(self.headers.get("Host") or ""))
            body = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    real_getaddrinfo = socket.getaddrinfo
    dns_broken = {"value": False}

    def fake_getaddrinfo(host, p, family=0, socktype=0, proto=0, flags=0):
        if host == "broker-dns-test.game.ntes":
            if dns_broken["value"]:
                raise socket.gaierror(11001, "getaddrinfo failed (NXDOMAIN)")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(p)))]
        return real_getaddrinfo(host, p, family, socktype, proto, flags)

    monkeypatch.setattr(http_client.socket, "getaddrinfo", fake_getaddrinfo)
    try:
        # 1. Normal DNS works -> connects and caches 127.0.0.1 on disk
        res1 = http_client.get_json(f"http://broker-dns-test.game.ntes:{port}/health", timeout=3.0)
        assert res1 == {"status": "ok"}
        assert cache_file.is_file()
        persisted = json.loads(cache_file.read_text(encoding="utf-8"))
        assert persisted["schema"] == http_client.DNS_FALLBACK_SCHEMA
        assert persisted["entries"]["broker-dns-test.game.ntes"]["ip"] == "127.0.0.1"

        # 2. Simulate process restart (clear memory) + DNS NXDOMAIN -> falls back to cached IP
        http_client.configure_dns_fallback_cache(cache_file, clear_memory=True)
        dns_broken["value"] = True
        res2 = http_client.get_json(f"http://broker-dns-test.game.ntes:{port}/health", timeout=3.0)
        assert res2 == {"status": "ok"}
        # Original Host header preserved even when dialing cached IP
        assert seen_hosts == [
            f"broker-dns-test.game.ntes:{port}",
            f"broker-dns-test.game.ntes:{port}",
        ]

        # 3. Literal IPs & localhost must never be cached
        http_client.record_dns_fallback_ip("127.0.0.1", "127.0.0.1")
        http_client.record_dns_fallback_ip("localhost", "127.0.0.1")
        assert http_client.get_dns_fallback_ip("127.0.0.1") is None
        assert http_client.get_dns_fallback_ip("localhost") is None

        # 4. Expired entry (>30d) is rejected and raises NXDOMAIN
        persisted["entries"]["broker-dns-test.game.ntes"]["updated_at"] = 1
        cache_file.write_text(json.dumps(persisted), encoding="utf-8")
        http_client.configure_dns_fallback_cache(cache_file, clear_memory=True)
        with pytest.raises(OSError):
            http_client.get_json(f"http://broker-dns-test.game.ntes:{port}/health", timeout=2.0)
    finally:
        server.shutdown()
        server.server_close()
        http_client.configure_dns_fallback_cache(None, clear_memory=True)
