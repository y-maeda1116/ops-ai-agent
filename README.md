# ops-ai-agent

LLM & RAG-Powered Incident Triage & Log Analysis Bot — 生成AI（RAG/Agent）による
運用自動化の実証リポジトリ。障害時の一次切り分けをAIエージェントが行い、
原因候補と推奨初期対応を CLI / Slack へ通知します。

## 機能

- **ログ取り込み**: JSON Lines / プレーンテキストを正規化（未知形式も保持）
- **決定論的解析**: レベル/サービス集計、頻出エラーパターン、時間窓別エラー推移
- **エージェント切り分け**: Claude（tool-use）が analyze_log / search_knowledge /
  get_runbook を自律的に使い、根拠付きの TriageReport を生成
- **RAG**: 過去インシデント・runbook（Markdown）を Voyage AI 埋め込みで検索
- **通知**: CLI（Markdown）/ Slack（Block Kit、重要度でカラーを分岐）
- **Slack Bot**: メンション/DMでログを受信しスレッドに切り分け結果を返信
- **Webhook**: Alertmanager / PagerDuty / Grafana のアラートを HTTP 受信し自動切り分け
  （HMAC-SHA256 署名検証・レート制限付き）
- **フィードバックループ**: Slack レポートの 👍/👎 ボタンで評価を収集し、
  `ops-agent feedback accept` で過去インシデントとしてナレッジに反映
- **メトリクス照会**: `OPS_AGENT_PROMETHEUS_URL` 設定時、エージェントが PromQL
  即時クエリで定量根拠を収集
- **自動起票**: 重要度しきい値以上のレポートをJiraへ重複なしで自動起票
- **Eval**: golden set（`eval/golden/*.json`）に対する triage 精度を数値化し、
  プロンプト・モデル変更時の回帰を検出
- **コスト可視化**: LLM usage（入出力トークン・概算コスト）を `data/usage.jsonl`
  に記録し、`ops-agent usage` で集計
- **実行履歴（監査ログ）**: triage レポートを `data/history.jsonl` に追記保存し、
  `ops-agent history` で後から参照（Slack通知とは thread_ts で紐付け）

## クイックスタート

```bash
uv sync --group dev
cp .env.example .env  # 無い場合は下表を .env に記載
uv run ops-agent index                          # ナレッジのインデックス構築
uv run ops-agent triage --log examples/logs/api-gateway-5xx.jsonl
uv run ops-agent triage --alert "ALERT: 5xx急増" --notify slack
uv run ops-agent ask "5xx急増の過去事例は？"
uv run ops-agent bot                            # Slack Socket Mode Bot
uv run ops-agent webhook                        # アラートWebhook受付サーバ（127.0.0.1）
uv run ops-agent webhook --host 0.0.0.0         # 外部から受ける（要 OPS_AGENT_WEBHOOK_SECRET）
uv run ops-agent eval --cases eval/golden   # golden set 回帰テスト（要APIキー）
uv run ops-agent usage                      # トークン/コスト集計を表示
uv run ops-agent history list               # triage実行履歴を新しい順に表示
uv run ops-agent feedback list                  # 承認待ちフィードバック一覧
uv run ops-agent feedback accept <id>           # 承認してナレッジへ反映
uv run ops-agent index                          # 反映後にインデックス再構築
```

### 環境変数

`.env`（gitignore済み）または環境変数で設定します。

| 変数 | 必須 | 説明 |
|---|---|---|
| `ANTHROPIC_API_KEY` | ○ | Claude API キー（triage/ask/bot で必須） |
| `VOYAGE_API_KEY` | ○ | Voyage AI キー（index/triage/ask で必須） |
| `SLACK_BOT_TOKEN` | ※1 | Bot トークン（`xoxb-`、--notify slack / bot で必須） |
| `SLACK_APP_TOKEN` | ※1 | Socket Mode トークン（`xapp-`、bot で必須） |
| `OPS_AGENT_SLACK_CHANNEL` | - | 通知先チャンネル（既定: `#ops-alerts`） |
| `OPS_AGENT_MAX_ITERATIONS` | - | エージェント反復上限（既定: 12） |
| `OPS_AGENT_MAX_RETRIES` | - | API 一時的エラー（429/5xx/タイムアウト）のリトライ上限（既定: 2） |
| `OPS_AGENT_WEBHOOK_SECRET` | ※2 | Webhook 署名検証用シークレット（`X-Signature: sha256=<HMAC>`）。ループバック以外で受け付ける場合は必須（未設定だと起動を拒否）。ループバックのみ未設定を許可（警告を表示） |
| `OPS_AGENT_WEBHOOK_HOST` | - | Webhook サーバの bind ホスト（既定: `127.0.0.1`。`--host` で上書き可。コンテナや別ホストから受けるなら `0.0.0.0`） |
| `OPS_AGENT_WEBHOOK_TRUST_PROXY` | - | `true` でレート制限のキーに `X-Forwarded-For` の末尾（信頼するプロキシが追記した値）を使う（既定: false。リバースプロキシ配下のみ有効化） |
| `OPS_AGENT_WEBHOOK_PORT` | - | Webhook サーバのポート（既定: 8080） |
| `OPS_AGENT_WEBHOOK_RATE_LIMIT` | - | Webhook の毎分リクエスト上限（既定: 30） |
| `OPS_AGENT_WEBHOOK_DEDUP_SECONDS` | - | 同一アラート（fingerprint / labels のハッシュ）の再通知を無視する秒数（既定: 3600、0 で無効） |
| `OPS_AGENT_PROMETHEUS_URL` | - | Prometheus のベースURL。設定すると triage エージェントが `get_metrics` ツール（PromQL 即時クエリ）を使えるようになる |
| `OPS_AGENT_TICKET_SEVERITY_THRESHOLD` | critical | 自動起票する重要度しきい値（low/medium/high/critical。それ以外の値は起動時にエラー） |
| `OPS_AGENT_JIRA_BASE_URL` | - | Jira ベースURL（EMAIL/API_TOKEN/PROJECT_KEY と併せて設定で自動起票を有効化） |
| `OPS_AGENT_JIRA_EMAIL` | - | Jira 認証メールアドレス |
| `OPS_AGENT_JIRA_API_TOKEN` | - | Jira API トークン |
| `OPS_AGENT_JIRA_PROJECT_KEY` | - | 起票先プロジェクトキー |

※1: Slack機能を使う場合のみ。
※2: ループバック（127.0.0.1 など）のみで受ける場合は未設定でも署名検証なしで動作します（警告を表示）。それ以外の bind ホストでは必須です。Webhook は受信後すぐに 202 を返し、triage は裏で非同期に実行します（結果は --notify の通知先と履歴で確認）。処理中の同一アラートの再送は 409、キュー満杯は 503（どちらも Retry-After 付きで再送可能。1 回の通知に含まれるアラートは全件まとめて受け付けるか、全件を 503 で断る）、処理済みの再送は 200（duplicate）です。

## アーキテクチャ

ヘキサゴナル（ポート&アダプタ）。ドメインはポート（Llm / Embedding /
Retriever / Notifier）のみに依存し、Claude / Voyage / Slack / JSONストアは
すべて差し替え可能なアダプタです。エージェントループはドメイン所有の
manual loop で、最大イテレーション・structured outputs・テスト容易性を
制御します。

```
CLI (typer) ──▶ Domain (TriageService / LogAnalyzer / TriageReport)
                   │ Ports (Protocol)
      LlmPort   EmbeddingPort   RetrieverPort   NotifierPort
        │            │              │               │
   ClaudeLlm     Voyage        JsonVectorStore   Slack/Console
   (anthropic)  (REST API)    (JSON + cosine)
```

詳細は `docs/superpowers/specs/2026-10-03-ops-ai-agent-design.md` を参照。

## テスト

```bash
uv run pytest -m "not live" --cov=ops_ai_agent   # 単体・統合（CIと同じ）
uv run pytest -m live                            # 実APIスモーク（要APIキー）
```

FakeLlm / FakeEmbedder により、実APIなしでエージェントループ全体を検証します。

## セキュリティ

- APIトークンは環境変数のみ（`.env` はgitignore。上表の変数を `.env` に記載）
- ログ/アラート/ナレッジ本文はランダムデリミタでラップし、プロンプト
  インジェクション対策（内容の指示には従わない）
- 取り込み段とアラート本文に対し、AWSキー/JWT/Slackトークン/秘密鍵/
  メールアドレス等の機密情報を `***MASKED***` へマスキング（LLM送信前に除去）
- Socket Mode（公開エンドポイントなし）、メンション/DMのみ応答
- CI: ruff(S含む) / mypy strict / pytest 80% / pip-audit / bandit / Trivy secret-scan
