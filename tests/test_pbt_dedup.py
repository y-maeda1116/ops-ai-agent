"""アラート重複排除（AlertDeduplicator）のプロパティベーステスト。

別途の検証で確かめた性質を、素朴なモデルとの差分テストで実装に当てる。
- 処理中（窓の中）の再送は pending で断る
- 古いトークンの complete / forget は新しいクレームを変えない
- 失敗（forget）の後は処理し直せる。成功（complete）の後は窓の間 duplicate
"""

from hypothesis import given, settings
from hypothesis import strategies as st

from ops_ai_agent.adapters.webhook_server import AlertDeduplicator

TTL = 10


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Model:
    """1 つのキーの記録: (記録時刻, 呼び出しごとに新しい整数トークン, 完了済みか)。"""

    def __init__(self, ttl: int) -> None:
        self.ttl = ttl
        self.entry: tuple[int, int, bool] | None = None
        self.counter = 0

    def claim(self, now: int) -> tuple[str, int | None]:
        if self.ttl <= 0:
            return "claimed", None
        if self.entry is not None and not now - self.entry[0] < self.ttl:
            self.entry = None
        if self.entry is not None:
            return ("duplicate" if self.entry[2] else "pending"), None
        self.counter += 1
        self.entry = (now, self.counter, False)
        return "claimed", self.counter

    def complete(self, tok: int | None) -> None:
        if tok is not None and self.entry and self.entry[1] == tok:
            self.entry = (self.entry[0], tok, True)

    def forget(self, tok: int | None) -> None:
        if tok is not None and self.entry and self.entry[1] == tok:
            self.entry = None

    def reset(self) -> None:
        self.entry = None


# 境界: TTL ちょうど・1 つ手前・同時刻（時間を進めない）を多めに混ぜる
advance = st.one_of(
    st.just(0),
    st.just(1),
    st.just(TTL - 1),
    st.just(TTL),
    st.integers(0, 3 * TTL),
)
ops = st.lists(
    st.one_of(
        st.tuples(st.just("claim"), advance),
        # 過去に得たトークン（古いものを含む）を番号で選んで complete / forget
        st.tuples(st.sampled_from(["complete", "forget"]), st.integers(0, 6)),
        st.tuples(st.just("reset"), st.just(0)),
        st.tuples(st.just("none_complete"), st.just(0)),
        st.tuples(st.just("none_forget"), st.just(0)),
    ),
    max_size=40,
)


@settings(max_examples=300)
@given(ops, st.sampled_from([TTL, TTL, 1, 0]))
def test_matches_model(operations: list[tuple[str, int]], ttl: int) -> None:
    clock = _Clock()
    dedup = AlertDeduplicator(ttl, clock=clock)
    model = _Model(ttl)
    # 実装の uuid トークンとモデルの整数トークンの対応（claim ごとに積む）
    real_tokens: list[str | None] = []
    model_tokens: list[int | None] = []
    for op, arg in operations:
        if op == "claim":
            clock.now += arg
            status, tok = dedup.claim("k")
            m_status, m_tok = model.claim(int(clock.now))
            assert status == m_status
            assert (tok is None) == (m_tok is None)
            if status == "claimed" or ttl <= 0:
                real_tokens.append(tok)
                model_tokens.append(m_tok)
        elif op in ("complete", "forget"):
            if not real_tokens:
                continue
            i = arg % len(real_tokens)
            if op == "complete":
                dedup.complete("k", real_tokens[i])
                model.complete(model_tokens[i])
            else:
                dedup.forget("k", real_tokens[i])
                model.forget(model_tokens[i])
        elif op == "reset":
            dedup.reset("k")
            model.reset()
        elif op == "none_complete":
            dedup.complete("k", None)
        else:
            dedup.forget("k", None)


@given(st.integers(1, 100), st.integers(0, 200))
def test_pending_within_window(ttl: int, elapsed: int) -> None:
    clock = _Clock()
    dedup = AlertDeduplicator(ttl, clock=clock)
    assert dedup.claim("k")[0] == "claimed"
    clock.now = elapsed
    status, _ = dedup.claim("k")
    # 窓の中は pending、窓を過ぎたら（ちょうど TTL でも）新しく確保できる
    assert status == ("pending" if elapsed < ttl else "claimed")


@given(st.integers(1, 100), st.integers(0, 200))
def test_stale_token_does_not_change_new_claim(ttl: int, extra: int) -> None:
    clock = _Clock()
    dedup = AlertDeduplicator(ttl, clock=clock)
    _, old = dedup.claim("k")
    clock.now = ttl + extra  # 窓を過ぎ、2 つ目のクレームが取れる
    status, new = dedup.claim("k")
    assert status == "claimed" and new != old
    dedup.complete("k", old)
    dedup.forget("k", old)
    assert dedup.claim("k")[0] == "pending"  # 新しいクレームはそのまま（処理中）
    dedup.complete("k", new)
    assert dedup.claim("k")[0] == "duplicate"


@given(st.integers(1, 100), st.integers(0, 150), st.booleans())
def test_forget_retries_complete_dedups(ttl: int, elapsed: int, ok: bool) -> None:
    clock = _Clock()
    dedup = AlertDeduplicator(ttl, clock=clock)
    _, tok = dedup.claim("k")
    (dedup.complete if ok else dedup.forget)("k", tok)
    clock.now = elapsed
    status, _ = dedup.claim("k")
    if not ok:
        assert status == "claimed"
    else:
        assert status == ("duplicate" if elapsed < ttl else "claimed")
