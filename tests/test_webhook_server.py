"""Webhook 受付サーバのテスト（エフェメラルポートで実ソケット使用）。"""

import hashlib
import hmac
import json
import socket
import threading
from collections.abc import Callable

import httpx
import pytest

from ops_ai_agent.adapters.webhook_server import (
    AlertWorker,
    SlidingWindowRateLimiter,
    WebhookConfigError,
    client_key,
    create_handler,
    is_loopback_host,
    validate_bind_security,
    verify_signature,
)
from ops_ai_agent.domain.models import TriageReport
from ops_ai_agent.domain.webhook import NormalizedAlert

_SECRET = "whsec-test"
_ALERTMANAGER = {
    "alerts": [
        {
            "labels": {"alertname": "HighErrorRate", "severity": "critical"},
            "annotations": {"description": "5xx急増"},
        }
    ]
}


def _sign(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _report() -> TriageReport:
    return TriageReport(
        severity="high",
        summary="要約",
        possible_causes=[],
        recommended_actions=[],
        referenced_incidents=[],
        confidence="medium",
        requires_human_escalation=False,
    )


_worker: AlertWorker | None = None


def _wait_idle() -> None:
    assert _worker is not None
    _worker.wait_idle()


def _start_server(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None = _SECRET,
    max_per_minute: int = 100,
):
    handler_cls = create_handler(
        on_alert, secret=secret, rate_limiter=SlidingWindowRateLimiter(max_per_minute)
    )
    from http.server import ThreadingHTTPServer

    global _worker  # noqa: PLW0603
    _worker = handler_cls.worker  # type: ignore[attr-defined]

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/webhook"

    def shutdown():
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    return url, shutdown


class TestVerifySignature:
    def test_valid_signature_passes(self):
        body = b'{"a": 1}'
        assert verify_signature(body, _sign(body), _SECRET) is True

    def test_tampered_body_fails(self):
        assert verify_signature(b'{"a": 2}', _sign(b'{"a": 1}'), _SECRET) is False

    def test_missing_header_fails(self):
        assert verify_signature(b"{}", None, _SECRET) is False

    def test_wrong_secret_fails(self):
        body = b"{}"
        assert verify_signature(body, _sign(body, "other"), _SECRET) is False


class TestSlidingWindowRateLimiter:
    def test_allows_under_limit(self):
        limiter = SlidingWindowRateLimiter(3, clock=lambda: 100.0)
        assert [limiter.allow("ip1") for _ in range(3)] == [True, True, True]

    def test_blocks_over_limit(self):
        limiter = SlidingWindowRateLimiter(2, clock=lambda: 100.0)
        limiter.allow("ip1")
        limiter.allow("ip1")
        assert limiter.allow("ip1") is False

    def test_window_slides_by_time(self):
        now = 100.0
        limiter = SlidingWindowRateLimiter(1, clock=lambda: now)
        assert limiter.allow("ip1") is True
        assert limiter.allow("ip1") is False
        now = 160.0  # 60秒経過で窓から外れる
        assert limiter.allow("ip1") is True

    def test_keys_are_isolated(self):
        limiter = SlidingWindowRateLimiter(1, clock=lambda: 100.0)
        assert limiter.allow("ip1") is True
        assert limiter.allow("ip2") is True

    def test_concurrent_requests_do_not_exceed_limit(self):
        limiter = SlidingWindowRateLimiter(10, clock=lambda: 100.0)
        results: list[bool] = []

        def hit() -> None:
            results.append(limiter.allow("ip1"))

        threads = [threading.Thread(target=hit) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(True) == 10

    def test_expired_keys_are_swept(self):
        now = 100.0
        limiter = SlidingWindowRateLimiter(5, clock=lambda: now)
        for i in range(20):
            limiter.allow(f"spoofed-{i}")
        now = 300.0
        limiter.allow("real")
        assert list(limiter._hits) == ["real"]


class TestIPv6Server:
    def test_ipv6_loopback_binds(self):
        from ops_ai_agent.adapters.webhook_server import _ThreadingHTTPServerV6

        try:
            server = _ThreadingHTTPServerV6(
                ("::1", 0),
                create_handler(
                    lambda a: _report(),
                    secret=None,
                    rate_limiter=SlidingWindowRateLimiter(10),
                ),
            )
        except OSError:
            pytest.skip("IPv6 loopback unavailable")
        server.server_close()


class TestWebhookEndpoint:
    def test_valid_request_returns_report(self):
        received: list[NormalizedAlert] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            received.append(alert)
            return _report()

        url, shutdown = _start_server(on_alert)
        try:
            body = json.dumps(_ALERTMANAGER).encode()
            response = httpx.post(
                url, content=body, headers={"X-Signature": _sign(body)}
            )
            _wait_idle()
        finally:
            shutdown()
        assert response.status_code == 202
        assert response.json() == {"status": "accepted"}
        assert received[0].title == "HighErrorRate"

    def test_invalid_json_returns_400(self):
        url, shutdown = _start_server(lambda _a: _report())
        try:
            body = b"not json"
            response = httpx.post(
                url, content=body, headers={"X-Signature": _sign(body)}
            )
        finally:
            shutdown()
        assert response.status_code == 400

    def test_unknown_payload_returns_400(self):
        url, shutdown = _start_server(lambda _a: _report())
        try:
            body = b'{"foo": "bar"}'
            response = httpx.post(
                url, content=body, headers={"X-Signature": _sign(body)}
            )
        finally:
            shutdown()
        assert response.status_code == 400

    def test_bad_signature_returns_401(self):
        url, shutdown = _start_server(lambda _a: _report())
        try:
            body = json.dumps(_ALERTMANAGER).encode()
            response = httpx.post(
                url, content=body, headers={"X-Signature": _sign(body, "wrong")}
            )
        finally:
            shutdown()
        assert response.status_code == 401

    def test_missing_signature_returns_401_when_secret_set(self):
        url, shutdown = _start_server(lambda _a: _report())
        try:
            response = httpx.post(url, json=_ALERTMANAGER)
        finally:
            shutdown()
        assert response.status_code == 401

    def test_no_secret_accepts_unsigned(self):
        url, shutdown = _start_server(lambda _a: _report(), secret=None)
        try:
            response = httpx.post(url, json=_ALERTMANAGER)
        finally:
            shutdown()
        assert response.status_code == 202

    def test_rate_limit_returns_429(self):
        url, shutdown = _start_server(
            lambda _a: _report(), secret=None, max_per_minute=1
        )
        try:
            assert httpx.post(url, json=_ALERTMANAGER).status_code == 202
            assert httpx.post(url, json=_ALERTMANAGER).status_code == 429
        finally:
            shutdown()

    def test_triage_failure_does_not_leak_details_and_worker_survives(self):
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            if len(calls) == 1:
                msg = "APIキー sk-xxx が無効"
                raise RuntimeError(msg)
            return _report()

        url, shutdown = _start_server(on_alert, secret=None)
        try:
            first = httpx.post(url, json=_ALERTMANAGER)
            second = httpx.post(url, json=_ALERTMANAGER)
            _wait_idle()
        finally:
            shutdown()
        # 受信側には失敗が影響せず 202、失敗後もワーカーは次の処理を続ける
        assert first.status_code == 202
        assert "sk-xxx" not in first.text
        assert second.status_code == 202
        assert len(calls) == 2

    def test_response_does_not_wait_for_triage(self):
        started = threading.Event()
        release = threading.Event()

        def on_alert(_alert: NormalizedAlert) -> TriageReport:
            started.set()
            release.wait(timeout=10)
            return _report()

        url, shutdown = _start_server(on_alert, secret=None)
        try:
            response = httpx.post(url, json=_ALERTMANAGER, timeout=2)
            # triage はまだ終わっていない（ブロック中）のに応答が返っている
            assert response.status_code == 202
            assert started.wait(timeout=5)
            assert not release.is_set()
        finally:
            release.set()
            _wait_idle()
            shutdown()

    def test_invalid_content_length_returns_400(self):
        url, shutdown = _start_server(lambda _a: _report(), secret=None)
        port = int(url.rsplit(":", 1)[1].split("/")[0])
        try:
            # httpx は不正な Content-Length を送れないため生ソケットで送る
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(
                    b"POST /webhook HTTP/1.1\r\nHost: x\r\n"
                    b"Content-Length: abc\r\nConnection: close\r\n\r\n{}"
                )
                data = sock.recv(4096)
        finally:
            shutdown()
        assert data.startswith(b"HTTP/1.0 400") or data.startswith(b"HTTP/1.1 400")

    def test_get_returns_405(self):
        url, shutdown = _start_server(lambda _a: _report(), secret=None)
        try:
            response = httpx.get(url)
        finally:
            shutdown()
        assert response.status_code == 405


def _alert_for_queue() -> NormalizedAlert:
    return NormalizedAlert(
        source="alertmanager",
        title="t",
        description="d",
        severity=None,
        status="firing",
    )


class TestBindSecurity:
    def test_loopback_hosts(self):
        assert is_loopback_host("127.0.0.1")
        assert is_loopback_host("::1")
        assert is_loopback_host("localhost")

    def test_non_loopback_hosts(self):
        assert not is_loopback_host("0.0.0.0")  # noqa: S104
        assert not is_loopback_host("192.168.1.10")
        assert not is_loopback_host("example.com")
        assert not is_loopback_host("")

    def test_non_loopback_without_secret_is_rejected(self):
        with pytest.raises(WebhookConfigError, match="OPS_AGENT_WEBHOOK_SECRET"):
            validate_bind_security("0.0.0.0", None)  # noqa: S104

    def test_empty_secret_counts_as_unset(self):
        with pytest.raises(WebhookConfigError):
            validate_bind_security("0.0.0.0", "")  # noqa: S104

    def test_loopback_without_secret_warns(self):
        assert validate_bind_security("127.0.0.1", None) is True

    def test_secret_set_needs_no_warning(self):
        assert validate_bind_security("0.0.0.0", "s3cret") is False  # noqa: S104
        assert validate_bind_security("127.0.0.1", "s3cret") is False


class TestClientKey:
    def test_ignores_forwarded_for_by_default(self):
        assert client_key("10.0.0.1", "1.2.3.4", trust_proxy=False) == "10.0.0.1"

    def test_uses_last_forwarded_entry_when_trusted(self):
        key = client_key("10.0.0.1", "6.6.6.6, 1.2.3.4", trust_proxy=True)
        assert key == "1.2.3.4"

    def test_falls_back_to_peer_without_header(self):
        assert client_key("10.0.0.1", None, trust_proxy=True) == "10.0.0.1"


class TestAlertWorker:
    def test_submit_returns_false_when_queue_is_full(self):
        started = threading.Event()
        release = threading.Event()

        def on_alert(_alert: NormalizedAlert) -> TriageReport:
            started.set()
            release.wait(timeout=10)
            return _report()

        worker = AlertWorker(on_alert, max_queue=1)
        try:
            assert worker.submit(_alert_for_queue()) is True
            assert started.wait(timeout=5)  # 1件目は処理中でキューは空
            assert worker.submit(_alert_for_queue()) is True  # キューに1件
            assert worker.submit(_alert_for_queue()) is False  # 満杯
        finally:
            release.set()
            worker.wait_idle()


def test_client_key_ignores_non_ip_forwarded_value():
    assert client_key("10.0.0.1", "not-an-ip", trust_proxy=True) == "10.0.0.1"
