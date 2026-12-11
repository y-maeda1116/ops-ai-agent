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
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal

from ops_ai_agent.domain.models import TriageReport
from ops_ai_agent.domain.webhook import (
    NormalizedAlert,
    alert_key,
    is_resolved,
    parse_alert_payload,
)

_MAX_BODY_BYTES = 1_000_000
_MAX_QUEUE_SIZE = 100

# 処理結果の通知（成功なら True）
DoneCallback = Callable[[bool], None]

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


def url_host(host: str) -> str:
    """URL に埋め込むホスト表記（IPv6 アドレスは角かっこで囲む）。"""
    return f"[{host}]" if _is_ipv6_host(host) else host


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
    """受信したアラートを別スレッドで順に triage する（受信側は即時応答できる）。

    max_queue は処理待ち（実行中を除く）の上限。1 回の通知に含まれるアラートは
    submit_batch でまとめて積み、全件入るときだけ受け付ける（一部だけ積まない）。
    """

    def __init__(
        self,
        on_alert: Callable[[NormalizedAlert], TriageReport],
        max_queue: int = _MAX_QUEUE_SIZE,
    ) -> None:
        self._on_alert = on_alert
        self._max_queue = max_queue
        self._queue: queue.Queue[tuple[NormalizedAlert, DoneCallback | None]] = (
            queue.Queue()
        )
        self._waiting = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._run, name="alert-worker", daemon=True).start()

    def submit(
        self, alert: NormalizedAlert, on_done: DoneCallback | None = None
    ) -> bool:
        """1 件を積む。満杯なら False。

        on_done は処理後にワーカースレッドから呼ばれる（成功 True、失敗 False）。
        """
        return self.submit_batch([(alert, on_done)])

    def submit_batch(
        self, items: list[tuple[NormalizedAlert, DoneCallback | None]]
    ) -> bool:
        """全件をまとめて積む。全件が入らないときは 1 件も積まずに False。

        上限より大きい通知でも、処理待ちが空なら受け付ける（再送しても永久に
        入らない状態を避けるため）。
        """
        if not items:
            return True
        with self._lock:
            if self._waiting > 0 and self._waiting + len(items) > self._max_queue:
                return False
            self._waiting += len(items)
            for item in items:
                self._queue.put_nowait(item)
        return True

    def wait_idle(self) -> None:
        """積まれた処理がすべて終わるまで待つ（テスト用）。"""
        self._queue.join()

    def _run(self) -> None:
        while True:
            alert, on_done = self._queue.get()
            with self._lock:
                self._waiting -= 1
            succeeded = False
            try:
                self._on_alert(alert)
                succeeded = True
            except Exception:
                # 内部エラーの詳細は応答に含められないため、ログにのみ記録する
                logger.exception("triage failed: %s", alert.title)
            try:
                if on_done is not None:
                    on_done(succeeded)
            except Exception:
                logger.exception("on_done callback failed: %s", alert.title)
            finally:
                self._queue.task_done()


ClaimStatus = Literal["claimed", "pending", "duplicate"]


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


class AlertDeduplicator:
    """同一アラートの再通知（repeat_interval など）を一定時間抑止する。

    処理中（pending）と処理完了（done）を区別する。各クレームにはオーナー
    トークンを持たせ、失敗時の forget は自分のクレームのときだけ記録を消す。
    """

    def __init__(
        self, ttl_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        # key -> (記録時刻, オーナートークン, 完了済みか)
        self._seen: dict[str, tuple[float, str, bool]] = {}
        self._lock = threading.Lock()

    def claim(self, key: str) -> tuple[ClaimStatus, str | None]:
        """キーを確保する。(状態, オーナートークン) を返す。

        claimed: 新規に確保した（トークン付き。処理後に complete / forget を呼ぶ）
        pending: 別の処理が実行中（再試行可能な非 2xx を返すこと）
        duplicate: 窓内に処理済み
        """
        if self._ttl <= 0:
            return "claimed", None
        now = self._clock()
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if now - v[0] < self._ttl}
            entry = self._seen.get(key)
            if entry is not None:
                return ("duplicate" if entry[2] else "pending"), None
            token = uuid.uuid4().hex
            self._seen[key] = (now, token, False)
            return "claimed", token

    def complete(self, key: str, token: str | None) -> None:
        """自分のクレームを処理完了にする（以後の再送は duplicate になる）。"""
        if token is None:
            return
        with self._lock:
            entry = self._seen.get(key)
            if entry is not None and entry[1] == token:
                self._seen[key] = (entry[0], token, True)

    def forget(self, key: str, token: str | None) -> None:
        """処理に失敗した自分のクレームだけを外し、再送で再処理できるようにする。"""
        if token is None:
            return
        with self._lock:
            entry = self._seen.get(key)
            if entry is not None and entry[1] == token:
                del self._seen[key]

    def reset(self, key: str) -> None:
        """復旧通知で記録を無条件に消す（再発を握りつぶさない）。"""
        with self._lock:
            self._seen.pop(key, None)


def _finish_claim(
    dedup: AlertDeduplicator, key: str, token: str | None
) -> DoneCallback:
    """triage の結果で重複排除の記録を確定する（成功で completed、失敗で解放）。"""

    def done(succeeded: bool) -> None:
        if succeeded:
            dedup.complete(key, token)
        else:
            dedup.forget(key, token)

    return done


def create_handler(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None,
    rate_limiter: SlidingWindowRateLimiter,
    trust_proxy: bool = False,
    deduplicator: AlertDeduplicator | None = None,
    max_queue: int = _MAX_QUEUE_SIZE,
) -> type[BaseHTTPRequestHandler]:
    """設定済みのリクエストハンドラクラスを生成する。

    受信したアラートはワーカースレッドで triage し、HTTP 応答は 202 で即時に返す。
    ワーカーはクラス属性 `worker` で参照できる。
    """
    alert_worker = AlertWorker(on_alert, max_queue=max_queue)

    dedup = deduplicator or AlertDeduplicator(0)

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
                alerts = parse_alert_payload(payload)
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                # WebhookPayloadError は ValueError の子なのでここで捕捉される
                self._send_json(400, {"error": "unrecognized payload"})
                return
            skipped: list[dict[str, str]] = []
            pending = False
            to_submit: list[tuple[NormalizedAlert, str, str | None]] = []
            for alert in alerts:
                key = alert_key(alert)
                if is_resolved(alert):
                    # 復旧時は記録を消し、同一 fingerprint の再発を握りつぶさない
                    dedup.reset(key)
                    skipped.append({"title": alert.title, "reason": "resolved"})
                    continue
                status, token = dedup.claim(key)
                if status == "duplicate":
                    skipped.append({"title": alert.title, "reason": "duplicate"})
                    continue
                if status == "pending":
                    # 処理中は成功扱いにせず、送信元が再送できるよう非 2xx にする
                    skipped.append({"title": alert.title, "reason": "pending"})
                    pending = True
                    continue
                to_submit.append((alert, key, token))
            # 通知は再送時にまるごと届くため、一部だけ積むと受け付け済みの分が
            # 二重に処理されうる（重複排除が無効・期限切れのとき）。全件か 0 件かにする
            if not alert_worker.submit_batch(
                [(a, _finish_claim(dedup, k, t)) for a, k, t in to_submit]
            ):
                for alert, key, token in to_submit:
                    dedup.forget(key, token)
                    skipped.append({"title": alert.title, "reason": "queue full"})
                self._send_json(
                    503,
                    {"error": "queue full", "accepted": [], "skipped": skipped},
                    {"Retry-After": "5"},
                )
                return
            accepted = [alert.title for alert, _, _ in to_submit]
            result: dict[str, object] = {"accepted": accepted, "skipped": skipped}
            if pending:
                self._send_json(
                    409,
                    {"error": "alert is being processed, retry later", **result},
                    {"Retry-After": "5"},
                )
                return
            # triage は非同期で行うため、積んだ場合は 202 を即時に返す
            if accepted:
                self._send_json(202, {"status": "accepted", **result})
            else:
                self._send_json(200, {"status": "ignored", **result})

        def do_GET(self) -> None:  # noqa: N802
            self.send_error(405)

        def _send_json(
            self,
            status: int,
            payload: dict[str, object],
            headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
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
    dedup_seconds: float = 0,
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
        deduplicator=AlertDeduplicator(dedup_seconds),
    )
    server_cls = _ThreadingHTTPServerV6 if _is_ipv6_host(host) else ThreadingHTTPServer
    server = server_cls((host, port), handler_cls)
    server.serve_forever()
    return server  # pragma: no cover（serve_forever が戻らないため）
