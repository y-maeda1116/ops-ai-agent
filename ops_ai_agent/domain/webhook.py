"""Webhook ペイロードの正規化（Alertmanager / PagerDuty / Grafana 対応）。

外部アラートシステムの JSON を NormalizedAlert に正規化する。
"""

import hashlib
import json
from typing import Literal, cast

from pydantic import BaseModel


class WebhookPayloadError(ValueError):
    """既知のアラート形式として解釈できないペイロード。"""


class NormalizedAlert(BaseModel):
    """正規化済みアラート。"""

    source: Literal["alertmanager", "pagerduty", "grafana"]
    title: str
    description: str
    severity: str | None
    status: str
    # 同一アラートの再通知を判別するキー（未指定なら source と title から導出）
    fingerprint: str | None = None


# 復旧を表すステータス（Alertmanager/PagerDuty: resolved、Grafana: ok）
_RESOLVED_STATUSES = frozenset({"resolved", "ok"})


def is_resolved(alert: NormalizedAlert) -> bool:
    """復旧通知かどうか。復旧通知は triage の対象にしない。"""
    return alert.status.strip().lower() in _RESOLVED_STATUSES


def alert_key(alert: NormalizedAlert) -> str:
    """重複排除に使うキー（fingerprint があればそれ、なければ source:title）。"""
    return alert.fingerprint or f"{alert.source}:{alert.title}"


def parse_alert_payload(payload: dict[str, object]) -> list[NormalizedAlert]:
    """ペイロードを構造で判別し、正規化する（未知形式は WebhookPayloadError）。

    Alertmanager は複数アラートを1回の POST にまとめるため、全件を返す。
    """
    if _looks_like_alertmanager(payload):
        return _parse_alertmanager(payload)
    if _looks_like_pagerduty(payload):
        return [_parse_pagerduty(payload)]
    if _looks_like_grafana(payload):
        return [_parse_grafana(payload)]
    msg = "既知のアラート形式（Alertmanager/PagerDuty/Grafana）として解釈できません"
    raise WebhookPayloadError(msg)


def to_alert_text(alert: NormalizedAlert) -> str:
    """triage へ渡すアラート本文を生成する。"""
    lines = [
        f"source: {alert.source}",
        f"title: {alert.title}",
        f"description: {alert.description}",
        f"severity: {alert.severity or 'unknown'}",
        f"status: {alert.status}",
    ]
    return "\n".join(lines)


def _looks_like_alertmanager(payload: dict[str, object]) -> bool:
    alerts = payload.get("alerts")
    return isinstance(alerts, list) and len(alerts) > 0


def _looks_like_pagerduty(payload: dict[str, object]) -> bool:
    return isinstance(payload.get("incident"), dict)


def _looks_like_grafana(payload: dict[str, object]) -> bool:
    return "ruleId" in payload or "ruleName" in payload


def _parse_alertmanager(payload: dict[str, object]) -> list[NormalizedAlert]:
    alerts = cast(list[object], payload["alerts"])
    parsed: list[NormalizedAlert] = []
    for index, item in enumerate(alerts):
        if not isinstance(item, dict):
            msg = f"alerts[{index}] がオブジェクトではありません"
            raise WebhookPayloadError(msg)
        parsed.append(_parse_alertmanager_alert(item, payload))
    return parsed


def _parse_alertmanager_alert(
    item: dict[str, object], payload: dict[str, object]
) -> NormalizedAlert:
    labels = _as_dict(item.get("labels"))
    annotations = _as_dict(item.get("annotations"))
    description = str(
        annotations.get("description")
        or annotations.get("summary")
        or labels.get("alertname")
        or ""
    )
    status = str(item.get("status") or payload.get("status") or "unknown")
    return NormalizedAlert(
        source="alertmanager",
        title=str(labels.get("alertname") or "unknown"),
        description=description,
        severity=_opt_severity(labels.get("severity")),
        status=status,
        fingerprint=_alertmanager_fingerprint(item, labels),
    )


def _alertmanager_fingerprint(
    item: dict[str, object], labels: dict[str, object]
) -> str:
    """Alertmanager の fingerprint、なければ labels のハッシュを使う。"""
    given = item.get("fingerprint")
    if given:
        return f"alertmanager:{given}"
    canonical = json.dumps(labels, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
    return f"alertmanager:{digest}"


def _pagerduty_fingerprint(incident: dict[str, object]) -> str | None:
    """インシデント ID（なければ番号）。タイトル重複で別件を潰さないための安定キー。"""
    given = incident.get("id") or incident.get("incident_number")
    return f"pagerduty:{given}" if given else None


def _grafana_fingerprint(payload: dict[str, object]) -> str | None:
    """アラートルール ID（組織 ID があれば併用）。"""
    rule_id = payload.get("ruleId")
    if rule_id is None or rule_id == "":
        return None
    org_id = payload.get("orgId")
    prefix = f"grafana:{org_id}:" if org_id not in (None, "") else "grafana:"
    return f"{prefix}{rule_id}"


def _parse_pagerduty(payload: dict[str, object]) -> NormalizedAlert:
    incident = _as_dict(payload["incident"])
    # PagerDuty の urgency (high/low) をそのまま重要度として扱う
    return NormalizedAlert(
        source="pagerduty",
        title=str(incident.get("title") or "unknown"),
        description=str(incident.get("summary") or incident.get("title") or ""),
        severity=_opt_severity(incident.get("urgency")),
        status=str(incident.get("status") or "unknown"),
        fingerprint=_pagerduty_fingerprint(incident),
    )


def _parse_grafana(payload: dict[str, object]) -> NormalizedAlert:
    rule_name = payload.get("ruleName")
    title = str(rule_name or payload.get("title") or "unknown")
    return NormalizedAlert(
        source="grafana",
        title=title,
        description=str(payload.get("message") or title),
        severity=None,
        status=str(payload.get("state") or "unknown"),
        fingerprint=_grafana_fingerprint(payload),
    )


def _as_dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _opt_severity(value: object) -> str | None:
    return str(value) if value else None
