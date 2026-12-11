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
    AlertDeduplicator,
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
    deduplicator: AlertDeduplicator | None = None,
    max_queue: int | None = None,
):
    handler_cls = create_handler(
        on_alert,
        secret=secret,
        rate_limiter=SlidingWindowRateLimiter(max_per_minute),
        deduplicator=deduplicator,
        max_queue=max_queue if max_queue is not None else 100,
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
        assert response.json() == {
            "status": "accepted",
            "accepted": ["HighErrorRate"],
            "skipped": [],
        }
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

    def test_submit_batch_is_all_or_nothing(self):
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            started.set()
            release.wait(timeout=10)
            return _report()

        worker = AlertWorker(on_alert, max_queue=2)
        try:
            assert worker.submit(_alert_for_queue()) is True
            assert started.wait(timeout=5)  # 1件目は処理中で処理待ちは空
            assert worker.submit(_alert_for_queue()) is True  # 処理待ち 1 件
            # 2 件は入りきらないので 1 件も積まない
            assert worker.submit_batch([(_alert_for_queue(), None)] * 2) is False
        finally:
            release.set()
            worker.wait_idle()
        assert len(calls) == 2

    def test_oversized_batch_is_accepted_when_idle(self):
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            return _report()

        worker = AlertWorker(on_alert, max_queue=1)
        assert worker.submit_batch([(_alert_for_queue(), None)] * 3) is True
        worker.wait_idle()
        assert len(calls) == 3


def test_client_key_ignores_non_ip_forwarded_value():
    assert client_key("10.0.0.1", "not-an-ip", trust_proxy=True) == "10.0.0.1"


def _group(*items: tuple[str, str]) -> dict:
    return {
        "alerts": [
            {
                "status": status,
                "labels": {"alertname": name, "severity": "critical"},
                "annotations": {"description": name},
            }
            for name, status in items
        ]
    }


class TestAlertDeduplicator:
    def test_first_claims_then_pending_then_duplicate(self):
        dedup = AlertDeduplicator(60, clock=lambda: 100.0)
        status, token = dedup.claim("k")
        assert status == "claimed"
        assert token is not None
        assert dedup.claim("k") == ("pending", None)
        dedup.complete("k", token)
        assert dedup.claim("k") == ("duplicate", None)

    def test_expires_after_ttl(self):
        now = 100.0
        dedup = AlertDeduplicator(60, clock=lambda: now)
        assert dedup.claim("k")[0] == "claimed"
        now = 161.0
        assert dedup.claim("k")[0] == "claimed"

    def test_forget_allows_reprocessing(self):
        dedup = AlertDeduplicator(60, clock=lambda: 100.0)
        _, token = dedup.claim("k")
        dedup.forget("k", token)
        assert dedup.claim("k")[0] == "claimed"

    def test_forget_with_foreign_token_keeps_record(self):
        now = 100.0
        dedup = AlertDeduplicator(60, clock=lambda: now)
        _, old_token = dedup.claim("k")
        now = 161.0  # 最初の記録が失効し、別リクエストが確保して成功する
        _, new_token = dedup.claim("k")
        dedup.complete("k", new_token)
        dedup.forget("k", old_token)  # 古い試行の失敗
        assert dedup.claim("k") == ("duplicate", None)

    def test_reset_clears_even_completed_record(self):
        dedup = AlertDeduplicator(60, clock=lambda: 100.0)
        _, token = dedup.claim("k")
        dedup.complete("k", token)
        dedup.reset("k")
        assert dedup.claim("k")[0] == "claimed"

    def test_zero_ttl_disables(self):
        dedup = AlertDeduplicator(0)
        assert dedup.claim("k")[0] == "claimed"
        assert dedup.claim("k")[0] == "claimed"

    def test_keys_are_isolated(self):
        dedup = AlertDeduplicator(60, clock=lambda: 100.0)
        assert dedup.claim("a")[0] == "claimed"
        assert dedup.claim("b")[0] == "claimed"


class TestGroupedAlerts:
    def test_all_firing_alerts_in_group_are_triaged(self):
        received: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            received.append(alert.title)
            return _report()

        url, shutdown = _start_server(on_alert, secret=None)
        try:
            response = httpx.post(url, json=_group(("A", "firing"), ("B", "firing")))
            _wait_idle()
        finally:
            shutdown()
        assert response.status_code == 202
        assert received == ["A", "B"]
        assert response.json()["accepted"] == ["A", "B"]

    def test_resolved_alerts_are_skipped_without_triage(self):
        received: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            received.append(alert.title)
            return _report()

        url, shutdown = _start_server(on_alert, secret=None)
        try:
            response = httpx.post(url, json=_group(("A", "resolved"), ("B", "firing")))
            _wait_idle()
        finally:
            shutdown()
        assert response.status_code == 202
        assert received == ["B"]
        assert response.json()["skipped"] == [{"title": "A", "reason": "resolved"}]

    def test_resolved_only_payload_returns_200_without_calling_on_alert(self):
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            return _report()

        url, shutdown = _start_server(on_alert, secret=None)
        try:
            response = httpx.post(url, json=_group(("A", "resolved")))
            _wait_idle()
        finally:
            shutdown()
        assert response.status_code == 200
        assert calls == []
        assert response.json() == {
            "status": "ignored",
            "accepted": [],
            "skipped": [{"title": "A", "reason": "resolved"}],
        }

    def test_resend_is_deduplicated(self):
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            return _report()

        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(3600)
        )
        try:
            first = httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()  # triage 完了で completed になる
            second = httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()
        finally:
            shutdown()
        assert calls == ["A"]
        assert first.status_code == 202
        assert first.json()["accepted"] == ["A"]
        assert second.status_code == 200
        assert second.json()["skipped"] == [{"title": "A", "reason": "duplicate"}]

    def test_failed_alert_is_retried_on_resend_but_succeeded_one_is_not(self):
        calls: list[str] = []
        fail = {"B": True}

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            if fail.get(alert.title):
                msg = "boom"
                raise RuntimeError(msg)
            return _report()

        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(3600)
        )
        try:
            body = _group(("A", "firing"), ("B", "firing"))
            first = httpx.post(url, json=body)
            _wait_idle()  # B の失敗で確保が解放される
            fail["B"] = False
            second = httpx.post(url, json=body)
            _wait_idle()
            third = httpx.post(url, json=body)
        finally:
            shutdown()
        assert first.status_code == 202
        assert second.status_code == 202
        assert second.json()["accepted"] == ["B"]
        assert second.json()["skipped"] == [{"title": "A", "reason": "duplicate"}]
        assert third.status_code == 200
        assert calls == ["A", "B", "B"]

    def test_resolved_then_refire_is_triaged_again(self):
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            return _report()

        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(3600)
        )
        try:
            httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()
            httpx.post(url, json=_group(("A", "resolved")))
            third = httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()
        finally:
            shutdown()
        assert third.status_code == 202
        assert third.json()["accepted"] == ["A"]
        assert calls == ["A", "A"]

    def test_resend_while_pending_returns_retryable_409(self):
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            started.set()
            release.wait(timeout=5)
            return _report()

        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(3600)
        )
        try:
            # 202 は triage の完了を待たずに返る（処理中のまま）
            first = httpx.post(url, json=_group(("A", "firing")), timeout=10)
            assert started.wait(timeout=5)
            second = httpx.post(url, json=_group(("A", "firing")))
            release.set()
            _wait_idle()
            third = httpx.post(url, json=_group(("A", "firing")))
        finally:
            release.set()
            shutdown()
        assert first.status_code == 202
        assert second.status_code == 409
        assert second.headers["Retry-After"]
        assert second.json()["skipped"] == [{"title": "A", "reason": "pending"}]
        # 処理が終わると completed になり、以後の再送は重複扱い
        assert third.status_code == 200
        assert third.json()["skipped"] == [{"title": "A", "reason": "duplicate"}]
        assert calls == ["A"]

    def test_resend_after_failure_during_pending_window_is_not_lost(self):
        """処理中に失敗しても記録が残らず、次の再送で再処理される。"""
        attempts: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            attempts.append(alert.title)
            if len(attempts) == 1:
                msg = "boom"
                raise RuntimeError(msg)
            return _report()

        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(3600)
        )
        try:
            httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()
            retry = httpx.post(url, json=_group(("A", "firing")))
            _wait_idle()
        finally:
            shutdown()
        assert retry.status_code == 202
        assert attempts == ["A", "A"]

    def test_queue_full_rejects_whole_batch_without_dedup(self):
        release = threading.Event()
        started = threading.Event()
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            started.set()
            release.wait(timeout=5)
            return _report()

        # 重複排除なし（ttl 0）でも、再送で受け付け済みの分が二重に処理されない
        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=AlertDeduplicator(0), max_queue=2
        )
        try:
            httpx.post(url, json=_group(("A", "firing")))
            assert started.wait(timeout=5)  # A は処理中で処理待ちは空
            httpx.post(url, json=_group(("B", "firing")))  # 処理待ち 1 件
            full = httpx.post(url, json=_group(("C", "firing"), ("D", "firing")))
            release.set()
            _wait_idle()
            resend = httpx.post(url, json=_group(("C", "firing"), ("D", "firing")))
            _wait_idle()
        finally:
            release.set()
            shutdown()
        assert full.status_code == 503
        assert full.json()["accepted"] == []
        assert full.json()["skipped"] == [
            {"title": "C", "reason": "queue full"},
            {"title": "D", "reason": "queue full"},
        ]
        assert resend.status_code == 202
        assert calls == ["A", "B", "C", "D"]

    def test_queue_full_releases_claim_and_returns_503(self):
        release = threading.Event()
        started = threading.Event()
        calls: list[str] = []

        def on_alert(alert: NormalizedAlert) -> TriageReport:
            calls.append(alert.title)
            started.set()
            release.wait(timeout=5)
            return _report()

        dedup = AlertDeduplicator(3600)
        url, shutdown = _start_server(
            on_alert, secret=None, deduplicator=dedup, max_queue=1
        )
        try:
            httpx.post(url, json=_group(("A", "firing")))
            assert started.wait(timeout=5)  # A は処理中でキューは空
            httpx.post(url, json=_group(("B", "firing")))  # キューに1件
            full = httpx.post(url, json=_group(("C", "firing")))
            release.set()
            _wait_idle()
            resend = httpx.post(url, json=_group(("C", "firing")))
            _wait_idle()
        finally:
            release.set()
            shutdown()
        assert full.status_code == 503
        assert full.headers["Retry-After"]
        assert full.json()["skipped"] == [{"title": "C", "reason": "queue full"}]
        # 積めなかった C は確保が外れ、再送で処理される
        assert resend.status_code == 202
        assert calls == ["A", "B", "C"]
