"""チケット起票のしきい値のプロパティベーステスト（別途の検証で確かめた性質）。

性質: 起票するのは、どちらも既知の値で、重要度がしきい値以上のときだけ。
書き間違い・表記ゆれで、起票が増える側に倒れない。
"""

from hypothesis import given
from hypothesis import strategies as st

from ops_ai_agent.domain.models import TriageReport
from ops_ai_agent.domain.ticketing import create_ticket_if_needed, severity_at_or_above

_KNOWN = ["low", "medium", "high", "critical"]
_RANK = {name: i for i, name in enumerate(_KNOWN)}
# 過去の不具合は、しきい値の書き間違いで全件起票したこと。境界の値を混ぜる。
_UNKNOWN = [
    "critcal",
    "Critical",
    "CRITICAL",
    "crit",
    "",
    " high",
    "high ",
    "none",
    "0",
]

known = st.sampled_from(_KNOWN)
any_level = st.one_of(
    known,
    known,
    st.sampled_from(_UNKNOWN),
    st.text(max_size=12),
)


def model(severity: str, threshold: str) -> bool:
    """モデル: どちらかが未知なら起票しない。両方既知なら順位で比べる。"""
    if severity not in _RANK or threshold not in _RANK:
        return False
    return _RANK[severity] >= _RANK[threshold]


@given(any_level, any_level)
def test_matches_model(severity: str, threshold: str) -> None:
    assert severity_at_or_above(severity, threshold) == model(severity, threshold)


@given(any_level, st.sampled_from(_UNKNOWN) | st.text(max_size=12))
def test_unknown_threshold_never_files(severity: str, threshold: str) -> None:
    if threshold in _RANK:
        return
    assert severity_at_or_above(severity, threshold) is False


@given(st.sampled_from(_UNKNOWN) | st.text(max_size=12), any_level)
def test_unknown_severity_never_files(severity: str, threshold: str) -> None:
    if severity in _RANK:
        return
    assert severity_at_or_above(severity, threshold) is False


@given(known, known, known)
def test_raising_threshold_never_adds_tickets(s: str, t: str, t2: str) -> None:
    lo, hi = sorted([t, t2], key=_RANK.__getitem__)
    if severity_at_or_above(s, hi):
        assert severity_at_or_above(s, lo)


class _Tickets:
    def __init__(self) -> None:
        self.n = 0

    def create_ticket(self, title: str, description: str, *, severity: str) -> str:
        self.n += 1
        return f"url-{self.n}"


class _Store:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    def contains(self, fingerprint: str) -> bool:
        return fingerprint in self.seen

    def record(self, fingerprint: str) -> None:
        self.seen.add(fingerprint)


@given(known, any_level, st.text(min_size=1, max_size=20))
def test_create_ticket_only_when_at_or_above(
    severity: str, threshold: str, summary: str
) -> None:
    report = TriageReport(
        severity=severity,  # type: ignore[arg-type]
        summary=summary,
        possible_causes=[],
        recommended_actions=[],
        referenced_incidents=[],
        confidence="low",
        requires_human_escalation=False,
    )
    tickets = _Tickets()
    url = create_ticket_if_needed(
        report, tickets, _Store(), threshold=threshold, title="t", description="d"
    )
    assert (url is not None) == model(severity, threshold)
    assert tickets.n == (1 if url is not None else 0)
