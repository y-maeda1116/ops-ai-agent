"""Webhook 受付HTTPサーバ（stdlib http.server、署名検証・レート制限付き）。"""

import hashlib
import hmac
import ipaddress
import json
import logging
import queue
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ops_ai_agent.domain.models import TriageReport
from ops_ai_agent.domain.webhook import (
    NormalizedAlert,
    WebhookPayloadError,
    parse_alert_payload,
)

_MAX_BODY_BYTES = 1_000_000
_MAX_QUEUE_SIZE = 100

logger = logging.getLogger(__name__)


class WebhookConfigError(ValueError):
    """Webhook サーバの起動設定が安全でない（起動を拒否する）。"""


def is_loopback_host(host: str) -> bool:
    """bind 先がループバックのみか（ホスト名は localhost 以外は非ループバック扱い）。"""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _ThreadingHTTPServerV6(ThreadingHTTPServer):
    """IPv6 アドレス（::1 など）で bind するためのサーバ。"""

    address_family = socket.AF_INET6


def _is_ipv6_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False


def validate_bind_security(host: str, secret: str | None) -> bool:
    """bind 先とシークレットの組み合わせを検証する。

    非ループバックで secret 未設定なら WebhookConfigError。
    ループバックで secret 未設定なら True（呼び出し側が警告する）、設定済みなら False。
    """
    if secret:
        return False
    if is_loopback_host(host):
        return True
    msg = (
        f"{host} で受け付けるには OPS_AGENT_WEBHOOK_SECRET の設定が必要です"
        "（未設定のままだと誰でも triage を起動できます）"
    )
    raise WebhookConfigError(msg)


def client_key(peer_ip: str, forwarded_for: str | None, *, trust_proxy: bool) -> str:
    """レート制限のキー。信頼するプロキシ配下では X-Forwarded-For の末尾を使う。

    末尾はプロキシ自身が追記した値で、クライアントが偽装できない。
    """
    if trust_proxy and forwarded_for:
        last = forwarded_for.split(",")[-1].strip()
        try:
            ipaddress.ip_address(last)
        except ValueError:
            return peer_ip  # IP として不正な値はキーにしない
        return last
    return peer_ip


class AlertWorker:
    """受信したアラートを別スレッドで順に triage する（受信側は即時応答できる）。"""

    def __init__(
        self,
        on_alert: Callable[[NormalizedAlert], TriageReport],
        max_queue: int = _MAX_QUEUE_SIZE,
    ) -> None:
        self._on_alert = on_alert
        self._queue: queue.Queue[NormalizedAlert] = queue.Queue(maxsize=max_queue)
        threading.Thread(target=self._run, name="alert-worker", daemon=True).start()

    def submit(self, alert: NormalizedAlert) -> bool:
        """キューへ積む。満杯なら False。"""
        try:
            self._queue.put_nowait(alert)
        except queue.Full:
            return False
        return True

    def wait_idle(self) -> None:
        """積まれた処理がすべて終わるまで待つ（テスト用）。"""
        self._queue.join()

    def _run(self) -> None:
        while True:
            alert = self._queue.get()
            try:
                self._on_alert(alert)
            except Exception:
                # 内部エラーの詳細は応答に含められないため、ログにのみ記録する
                logger.exception("triage failed: %s", alert.title)
            finally:
                self._queue.task_done()


def verify_signature(body: bytes, header: str | None, secret: str) -> bool:
    """X-Signature（sha256=<hex>）を constant-time 比較で検証する。"""
    if header is None:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip())


class SlidingWindowRateLimiter:
    """クライアントキー単位のスライディングウィンドウ（60秒）レート制限。"""

    def __init__(
        self, max_per_minute: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._max = max_per_minute
        self._clock = clock
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = clock()

    def allow(self, key: str) -> bool:
        # 接続ごとにスレッドが動くため、読み取りと更新を原子的に行う
        with self._lock:
            now = self._clock()
            window_start = now - 60.0
            self._sweep(now, window_start)
            hits = [t for t in self._hits.get(key, []) if t > window_start]
            if len(hits) >= self._max:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True

    def _sweep(self, now: float, window_start: float) -> None:
        """窓を過ぎたキーを定期的に捨てる（キー数の無制限な増加を防ぐ）。"""
        if now - self._last_sweep < 60.0:
            return
        self._last_sweep = now
        self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > window_start}


def create_handler(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None,
    rate_limiter: SlidingWindowRateLimiter,
    trust_proxy: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """設定済みのリクエストハンドラクラスを生成する。

    受信したアラートはワーカースレッドで triage し、HTTP 応答は 202 で即時に返す。
    ワーカーはクラス属性 `worker` で参照できる。
    """
    alert_worker = AlertWorker(on_alert)

    class WebhookHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 (http.server の命名規約)
            key = client_key(
                self.client_address[0],
                self.headers.get("X-Forwarded-For"),
                trust_proxy=trust_proxy,
            )
            if not rate_limiter.allow(key):
                self._send_json(429, {"error": "rate limit exceeded"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json(400, {"error": "invalid body"})
                return
            if length <= 0 or length > _MAX_BODY_BYTES:
                self._send_json(400, {"error": "invalid body"})
                return
            body = self.rfile.read(length)
            if secret is not None and not verify_signature(
                body, self.headers.get("X-Signature"), secret
            ):
                self._send_json(401, {"error": "invalid signature"})
                return
            try:
                payload = json.loads(body.decode())
                if not isinstance(payload, dict):
                    raise ValueError("top-level must be an object")
                alert = parse_alert_payload(payload)
            except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "unrecognized payload"})
                return
            except WebhookPayloadError:
                self._send_json(400, {"error": "unrecognized payload"})
                return
            if not alert_worker.submit(alert):
                self._send_json(503, {"error": "queue full"})
                return
            self._send_json(202, {"status": "accepted"})

        def do_GET(self) -> None:  # noqa: N802
            self.send_error(405)

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            pass  # アクセスログは任意のロガーへ差し替え可能にするため無効化

    WebhookHandler.worker = alert_worker  # type: ignore[attr-defined]
    return WebhookHandler


def run_webhook_server(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None,
    max_per_minute: int,
    host: str = "127.0.0.1",
    port: int = 8080,
    trust_proxy: bool = False,
) -> ThreadingHTTPServer:
    """サーバを構築して serve_forever を開始する（ブロッキング）。

    非ループバックで secret 未設定の場合は WebhookConfigError で起動を拒否する。
    """
    secret = secret or None
    if validate_bind_security(host, secret):
        logger.warning(
            "OPS_AGENT_WEBHOOK_SECRET が未設定です。署名検証なしで %s で受け付けます",
            host,
        )
    handler_cls = create_handler(
        on_alert,
        secret=secret,
        rate_limiter=SlidingWindowRateLimiter(max_per_minute),
        trust_proxy=trust_proxy,
    )
    server_cls = _ThreadingHTTPServerV6 if _is_ipv6_host(host) else ThreadingHTTPServer
    server = server_cls((host, port), handler_cls)
    server.serve_forever()
    return server  # pragma: no cover（serve_forever が戻らないため）
