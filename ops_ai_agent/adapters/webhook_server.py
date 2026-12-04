"""Webhook 受付HTTPサーバ（stdlib http.server、署名検証・レート制限付き）。"""

import hashlib
import hmac
import json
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

    def allow(self, key: str) -> bool:
        now = self._clock()
        window_start = now - 60.0
        hits = [t for t in self._hits.get(key, []) if t > window_start]
        if len(hits) >= self._max:
            self._hits[key] = hits
            return False
        hits.append(now)
        self._hits[key] = hits
        return True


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


def create_handler(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None,
    rate_limiter: SlidingWindowRateLimiter,
    deduplicator: AlertDeduplicator | None = None,
) -> type[BaseHTTPRequestHandler]:
    """設定済みのリクエストハンドラクラスを生成する。"""

    dedup = deduplicator or AlertDeduplicator(0)

    class WebhookHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 (http.server の命名規約)
            if not rate_limiter.allow(self.client_address[0]):
                self._send_json(429, {"error": "rate limit exceeded"})
                return
            length = int(self.headers.get("Content-Length") or 0)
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
            reports: list[dict[str, object]] = []
            skipped: list[dict[str, str]] = []
            failed = False
            pending = False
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
                try:
                    report = on_alert(alert)
                except Exception:
                    # 内部エラーの詳細は漏らさず、サーバログにのみ記録する
                    self.log_error("triage failed")
                    dedup.forget(key, token)
                    failed = True
                    continue
                dedup.complete(key, token)
                reports.append(report.model_dump(mode="json"))
            result: dict[str, object] = {"processed": reports, "skipped": skipped}
            if failed:
                # 再送時は成功済みが重複排除され、失敗分だけ再処理される
                self._send_json(502, {"error": "triage failed", **result})
                return
            if pending:
                self._send_json(
                    409,
                    {"error": "alert is being processed, retry later", **result},
                    {"Retry-After": "5"},
                )
                return
            self._send_json(200, result)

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

    return WebhookHandler


def run_webhook_server(
    on_alert: Callable[[NormalizedAlert], TriageReport],
    *,
    secret: str | None,
    max_per_minute: int,
    dedup_seconds: float = 0,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """サーバを構築して serve_forever を開始する（ブロッキング）。"""
    handler_cls = create_handler(
        on_alert,
        secret=secret,
        rate_limiter=SlidingWindowRateLimiter(max_per_minute),
        deduplicator=AlertDeduplicator(dedup_seconds),
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.serve_forever()
    return server  # pragma: no cover（serve_forever が戻らないため）
