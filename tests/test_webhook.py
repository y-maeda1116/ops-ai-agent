"""Webhook ペイロード正規化のテスト。"""

import pytest

from ops_ai_agent.domain.webhook import (
    NormalizedAlert,
    WebhookPayloadError,
    alert_key,
    is_resolved,
    parse_alert_payload,
    to_alert_text,
)

_ALERTMANAGER = {
    "version": "4",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "HighErrorRate",
                "service": "api",
                "severity": "critical",
            },
            "annotations": {
                "description": "5xxレートが5%を超えました",
                "summary": "high error rate",
            },
            "startsAt": "2026-10-19T00:00:00Z",
        }
    ],
}

_PAGERDUTY = {
    "event_type": "incident.triggered",
    "resource_type": "incident",
    "incident": {
        "id": "PT123",
        "title": "DB CPU高負荷",
        "status": "triggered",
        "urgency": "high",
        "summary": "DBサーバのCPUが95%を超過",
    },
}

_GRAFANA = {
    "ruleId": 1,
    "ruleName": "High latency",
    "state": "alerting",
    "title": "[Alerting] High latency",
    "message": "p99が1秒を超えました",
}


def test_parse_alertmanager_payload():
    (alert,) = parse_alert_payload(_ALERTMANAGER)
    assert alert.source == "alertmanager"
    assert alert.title == "HighErrorRate"
    assert alert.description == "5xxレートが5%を超えました"
    assert alert.severity == "critical"
    assert alert.status == "firing"


def test_parse_alertmanager_uses_summary_when_no_description():
    payload = {
        "alerts": [
            {
                "labels": {"alertname": "Latency"},
                "annotations": {"summary": "応答遅延"},
            }
        ]
    }
    (alert,) = parse_alert_payload(payload)
    assert alert.description == "応答遅延"


def test_parse_pagerduty_payload():
    (alert,) = parse_alert_payload(_PAGERDUTY)
    assert alert.source == "pagerduty"
    assert alert.title == "DB CPU高負荷"
    assert alert.description == "DBサーバのCPUが95%を超過"
    assert alert.severity == "high"
    assert alert.status == "triggered"


def test_parse_grafana_payload():
    (alert,) = parse_alert_payload(_GRAFANA)
    assert alert.source == "grafana"
    assert alert.title == "High latency"
    assert alert.description == "p99が1秒を超えました"
    assert alert.status == "alerting"


def test_unknown_payload_raises():
    with pytest.raises(WebhookPayloadError):
        parse_alert_payload({"foo": "bar"})


def test_alertmanager_without_alerts_raises():
    with pytest.raises(WebhookPayloadError):
        parse_alert_payload({"version": "4", "alerts": []})


def test_to_alert_text_contains_fields():
    text = to_alert_text(parse_alert_payload(_ALERTMANAGER)[0])
    assert "alertmanager" in text
    assert "HighErrorRate" in text
    assert "5xxレートが5%を超えました" in text
    assert "critical" in text


def _alertmanager_item(name: str, status: str = "firing", **labels: str) -> dict:
    return {
        "status": status,
        "labels": {"alertname": name, "severity": "critical", **labels},
        "annotations": {"description": f"{name} 発生"},
    }


def test_alertmanager_group_returns_all_alerts():
    payload = {
        "status": "firing",
        "alerts": [
            _alertmanager_item("A"),
            _alertmanager_item("B"),
            _alertmanager_item("C"),
        ],
    }
    alerts = parse_alert_payload(payload)
    assert [a.title for a in alerts] == ["A", "B", "C"]


def test_alertmanager_non_object_alert_raises():
    with pytest.raises(WebhookPayloadError):
        parse_alert_payload({"alerts": [_alertmanager_item("A"), "oops"]})


def test_alertmanager_fingerprint_uses_given_value():
    item = _alertmanager_item("A")
    item["fingerprint"] = "abc123"
    (alert,) = parse_alert_payload({"alerts": [item]})
    assert alert.fingerprint == "alertmanager:abc123"


def test_alertmanager_fingerprint_is_stable_hash_of_labels():
    first = parse_alert_payload({"alerts": [_alertmanager_item("A", service="api")]})
    again = parse_alert_payload({"alerts": [_alertmanager_item("A", service="api")]})
    other = parse_alert_payload({"alerts": [_alertmanager_item("A", service="db")]})
    assert first[0].fingerprint == again[0].fingerprint
    assert first[0].fingerprint != other[0].fingerprint


def test_alertmanager_alert_status_overrides_group_status():
    payload = {
        "status": "firing",
        "alerts": [
            _alertmanager_item("A", "firing"),
            _alertmanager_item("B", "resolved"),
        ],
    }
    alerts = parse_alert_payload(payload)
    assert [is_resolved(a) for a in alerts] == [False, True]


def _normalized(status: str) -> NormalizedAlert:
    return NormalizedAlert(
        source="grafana", title="t", description="d", severity=None, status=status
    )


def test_is_resolved_covers_resolved_and_ok():
    assert is_resolved(_normalized("resolved"))
    assert is_resolved(_normalized("Resolved"))
    assert is_resolved(_normalized("ok"))
    assert not is_resolved(_normalized("firing"))
    assert not is_resolved(_normalized("alerting"))


def test_alert_key_falls_back_to_source_and_title():
    assert alert_key(_normalized("firing")) == "grafana:t"


def test_pagerduty_fingerprint_uses_incident_id():
    (alert,) = parse_alert_payload(_PAGERDUTY)
    assert alert.fingerprint == "pagerduty:PT123"
    other = {"incident": {**_PAGERDUTY["incident"], "id": "PT999"}}
    (same_title,) = parse_alert_payload(other)
    assert alert_key(alert) != alert_key(same_title)


def test_grafana_fingerprint_uses_rule_id():
    (alert,) = parse_alert_payload(_GRAFANA)
    assert alert.fingerprint == "grafana:1"
    renamed = {**_GRAFANA, "ruleName": "other", "ruleId": 2}
    (other,) = parse_alert_payload(renamed)
    assert alert_key(alert) != alert_key(other)
    (resolved,) = parse_alert_payload({**_GRAFANA, "state": "ok"})
    assert alert_key(alert) == alert_key(resolved)


def test_grafana_without_rule_id_falls_back_to_title():
    (alert,) = parse_alert_payload({"ruleName": "x", "state": "alerting"})
    assert alert.fingerprint is None
