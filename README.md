# Slack PM Agent

**2026-09-07更新**：`/today`、通知からの着手・延期・見送り、稼働時間・通知強度、
登録・完了の途中失敗からの復旧を追加しました。
更新前に [導入手順と現在の仕様](docs/upgrade_20260907.md) を確認してください。
Notionの **Agent Request（Text）** 列と、Slackの **/today** コマンドの登録が必要です。

Slack (Socket Mode) と Notion を連携させた、妥協のない厳格なPM型パーソナルタスク管理AIエージェント。
`#inbox` の自然文または `/task` のフォームでタスクを登録する。
締切・優先度・見積もり時間は必須で、5分着手アクションはP0のみ、開始予定はP0/P1のみ必須。
AIが推定した項目は承認カードで確認し、必要項目が確定したらNotionに登録・カード化する。
着手後は休憩を挟んだ実作業時間を計測し、完了時に見積もりとの乖離を指摘する。

## 構成

| ファイル | 役割 |
|---|---|
| `pure.py` | 副作用のない純関数・スキーマ定数の集約モジュール。環境変数・ネットワークに一切依存しない |
| `agent.py` | Slack Bolt (Socket Mode) 本体。`Settings`/`configure()`で初期化を`main()`に集約し、`import agent`自体は副作用ゼロ |
| `notion_task_client.py` | Notion DB との読み書きラッパー。書き込みは`_write_lock`で直列化 |
| `scheduler.py` | APScheduler による朝会・夕会・期限超過巡回ジョブ、および `block_task()` 共通ヘルパ |
| `notification_policy.py` | 稼働曜日・時間帯・通知強度の判定、および通知の操作ボタン |
| `tests/` | pytest によるユニットテスト(Slack/Notion/Anthropicは全てモック。ネットワーク遮断状態でも実行可能) |
| `data/state.json` | スレッドごとの対話状態・タイマー・リマインド・書き込みキューを永続化。初回実行時に自動生成 |

**アーキテクチャ**: `pure.py`(依存なし) ← `notion_task_client.py` ← `agent.py` ← `scheduler.py` の順に
依存する一方向構成。`agent.py`の`Settings.from_env()`が唯一`os.environ`を読む場所で、
実際のSlack/Notion/Anthropicクライアント生成は`configure()`を通じて`main()`からしか呼ばれない
ため、`import agent`だけではネットワーク通信も環境変数読み取りも発生しない。

## 1. Slack アプリの準備

1. https://api.slack.com/apps から新規アプリを作成（"From scratch"）。
2. **Socket Mode** を有効化し、Basic Information > App-Level Tokens で `connections:write` スコープの
   トークンを発行 → `SLACK_APP_TOKEN` に設定。
3. **OAuth & Permissions** > Bot Token Scopes に以下を追加し、ワークスペースにインストール:
   - `chat:write`
   - `channels:history`（パブリックチャンネル運用の場合）
   - `groups:history`（プライベートチャンネル運用の場合）
   - `reactions:write`（activeスレッドへの👀リアクション用）
   - `users:read`
   - `commands`（`/task` スラッシュコマンド用）
   - 発行された Bot User OAuth Token を `SLACK_BOT_TOKEN` に設定。
4. **Event Subscriptions** を有効化し、Subscribe to bot events に `message.channels`
   （プライベート運用なら `message.groups`）を追加。Socket Mode のため Request URL は不要。
5. **Interactivity & Shortcuts** を ON にする（Socket Mode のため Request URL は不要）。
   モーダル（`/task` のタスク登録フォーム、完了報告フォーム）の送信受信に必須。
6. **Slash Commands** で `/task` を作成する（Socket Mode のため Request URL は不要）。
   - Command: `/task`
   - Short Description: `タスクを登録する`
   - Usage Hint: `[タスク名]`（引数はタスク名の初期値として使われる。省略可）
7. `#inbox` / `#daily-standup` / `#alerts` チャンネルにボットを招待し、各チャンネル ID
   （チャンネル名を右クリック → チャンネル詳細を表示 → 一番下にID）を `.env` に設定。

## 2. Notion の準備

1. https://www.notion.so/my-integrations でインテグレーションを作成し、Internal Integration Token を
   `NOTION_API_KEY` に設定。
2. 対象データベース（ID: `<YOUR_DATABASE_ID>`）の「…」メニュー > Connections から
   作成したインテグレーションを接続する。
   **注意**: 対象DBがページ内にインライン埋め込みされている場合、DB自体のID（テーブル右上の
   「…」→「View database」等で開いたURLのID）を取得すること。埋め込み元のページIDと
   取り違えないこと。
3. Notion-Version 2025-09-03 以降は Data Source API が必須になる。可能であれば `NOTION_DATA_SOURCE_ID`
   を明示的に取得して `.env` に設定すること（DBのデータソースが1つだけの場合は自動解決を試みるが、
   複数/取得失敗時は起動時ログにエラーが出て読み書きが全て失敗する。**実質必須**の設定である）。
4. データベースのプロパティを以下の名前・型で用意する（名称は完全一致が必要。**Working Time /
   Time Ratio / Date はエージェントが読み書きしないため対象外**）:

   | プロパティ名 | 型 | 用途 |
   |---|---|---|
   | `Task Name` | Title | |
   | `Status` | Status | 選択肢: `Ready` / `Clarifying` / `Inbox` / `In Progress` / `Blocked` / `Deferred` / `Done` |
   | `Priority` | Select | 選択肢: `P0 (当日必須)` / `P1 (週内必須)` / `P2 (余力があれば)` |
   | `Due Date` | Date | |
   | `Estimated Mins` | Number | |
   | `Micro Action` | Text | |
   | `Bottleneck` | Text | |
   | `PM Feedback` | Text | |
   | `Start Time` | Date（時刻あり） | 実際に「▶ 着手」を押した時刻(最初のセグメント開始) |
   | `End Time` | Date（時刻あり） | 「✅ 完了」を押した時刻 |
   | `Scheduled Start` | Date（時刻あり） | 稼働開始予定時刻。リマインドの発火基準 |
   | `Actual Mins` | Number | 休憩を除いた実作業分数 |
   | `Break Mins` | Number | 休憩合計分数 |
   | `Slack User` | Text | 登録者のSlack user_id（本人以外のボタン操作を拒否するため） |
   | `Time Block` | Select | 選択肢: `0:00-7:00` / `7:00-12:00` / `12:00-18:00` / `18:00-24:00`（稼働開始時刻から自動判定） |
   | `Actual Source` | Select | 選択肢: `timer` / `self_report`（`Actual Mins` の出所。タイマー計測かテキスト自己申告かを区別する） |
   | `Agent Request` | Text | 登録要求の識別子。通信障害後の再試行で既存ページを照合するために使用 |

   `Status` / `Priority` / `Time Block` / `Actual Source` は Notion 側の仕様上、存在しない
   選択肢を API から書き込めないため、上記の値を事前に手動で作成しておくこと。

   `Actual Source` は既存タスク（このプロパティ追加前に完了したもの）は空のまま残る。
   一括で `timer` を埋め戻さないこと（出所不明なものへの断定は、見積補正の精度をかえって
   損なう）。将来3つ目の選択肢を追加する場合、Notion のスキーマ更新 API は選択肢リストを
   丸ごと置き換えるため、既存の `timer` / `self_report` を必ず含めて指定すること。

   **触ってはいけないプロパティ**（Notion側のフォーミュラ、またはエージェント非管轄）:

   | プロパティ名 | 備考 |
   |---|---|
   | `Working Time` | Formula。`Actual Mins` があればそれを優先し、無ければ `End Time - Start Time` |
   | `Time Ratio` | Formula。`Working Time / Estimated Mins` |
   | `Date` | 既存の手動運用領域。エージェントからは読み書きしない |

## 3. 環境変数

```
copy .env.example .env
```

`.env.example` に全項目のコメントがある。主なもの:

| 変数 | 必須 | 説明 |
|---|---|---|
| `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` | ○ | |
| `ANTHROPIC_API_KEY` | ○ | |
| `ANTHROPIC_MODEL` | - | 既定 `claude-sonnet-4-6` |
| `NOTION_API_KEY` / `NOTION_DATABASE_ID` | ○ | |
| `NOTION_DATA_SOURCE_ID` | 実質必須 | 2-2節参照 |
| `CHANNEL_INBOX_ID` / `CHANNEL_STANDUP_ID` / `CHANNEL_ALERTS_ID` | ○ | |
| `TIMEZONE` | - | 既定 `Asia/Tokyo` |
| `STATE_DIR` | - | `data/state.json` の保存先ディレクトリ。既定 `/app/data`(Docker想定)。**Windows等でローカル実行する場合は `./data` を指定すること** |
| `ACCURACY_TOLERANCE` | - | 見積/実績の乖離許容範囲。既定 `0.20`(±20%) |
| `MAX_CONCURRENT_TASKS` | - | 同時に「進行中」にできるタスク数(WIP制限)。既定 `1` |
| `WORK_START` / `WORK_END` | - | 通知を送る時間帯。既定 `07:00`〜`23:00` |
| `WORK_DAYS` | - | 稼働曜日。月曜=0、日曜=6。既定は全曜日 |
| `NOTIFICATION_LEVEL` | - | `off` / `gentle` / `standard` / `strict`。既定 `standard` |
| `PM_FEEDBACK_MAX_CHARS` | - | `PM Feedback`の文字数上限。超過分は古いエントリから削除する。既定 `8000` |

## 4. ローカル実行

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python agent.py
```

Windows でローカル実行する場合、`.env` の `STATE_DIR` を `./data` 等に設定すること
（既定値 `/app/data` はDockerコンテナ内のパスを想定しているため）。

## 5. Docker 実行

```
mkdir data   # 初回のみ。state.jsonの永続化用ディレクトリを用意
docker compose up -d --build
```

コンテナは非rootユーザーで実行され、HTTPサーバーを持たないため `agent.py` が1分間隔で更新する
ハートビートファイル(`data/heartbeat`)の新しさで `HEALTHCHECK` が生存確認を行う。
ログは `docker-compose.yml` で `max-size: 10m` / `max-file: 3` にローテーション設定済み。

`docker compose stop` / `down` が送る `SIGTERM` はグレースフルシャットダウンハンドラで受け、
スケジューラの実行中ジョブの完了を待ってから終了する(`stop_grace_period: 30s`)。

## 6. テスト

```
pip install -r requirements-dev.txt
pytest
```

Slack / Notion / Anthropic への実通信は一切行わず、すべてモックしている。`tests/conftest.py` が
実際の `data/state.json` に触れないよう保存先を一時ディレクトリへ差し替える。

## 動作フロー

### タスク登録

1. `#inbox` にタスクを投稿すると Claude が5項目（タスク名 / 締切 / 優先度 / 5分着手アクション /
   見積もり時間）を抽出する。1つでも曖昧・欠落があればスレッドで厳格に差し戻す
   （`clarify_count` が3回に達すると、差し戻しではなく**分解モード**に切り替わり、
   粒度が大きすぎるタスクを2〜5件のサブタスクに分解して提示する）。
2. 5項目が確定すると、Notion登録の前に**いつから着手するか**を確認する。「あとで」等の曖昧な
   回答は却下する。締切超過の時刻・過去の時刻・既存タスクとの時間帯重複（`Scheduled Start` +
   `Estimated Mins` の区間）は却下し、再提出を求める。
3. 開始時刻が確定すると Notion にページが作成され（`Scheduled Start` / `Time Block` /
   `Slack User` を含む）、ボタン付きカードがスレッドに投稿される。稼働開始予定時刻には
   リマインドが飛ぶ（未着手が続くと+15分/+30分で段階的に追及し、+30分でステータスを
   `Blocked` に変更する）。

### カードのボタン（タイマー状態に応じて動的に変化する）

| 状態 | ボタン |
|---|---|
| 未着手 | `▶ 着手` / `⚠️ 相談` / `⏳ 延期` |
| 作業中 | `☕ 休憩` / `✅ 完了` / `⚠️ 相談` / `⏳ 延期` |
| 休憩中 | `▶️ 再開` / `✅ 完了` / `⚠️ 相談` / `⏳ 延期` |
| 完了 | なし（実績サマリのみ表示） |

- **▶ 着手**: Notion のステータスを `In Progress` に更新しタイマー開始。`Blocked` / `Deferred`
  からの着手も許可する（期限超過等からの復帰経路）。他に進行中/休憩中のタスクがある場合は
  WIP制限により拒否する（同時に1件のみ、既定）。24時間以上放置されたタイマーは日次GCで
  自動的に中断（`abandoned`）され、WIPロックが解除された上で再着手できる。
- **☕ 休憩** / **▶️ 再開**: ローカルのタイマー状態のみ変更（Notionのステータスは`In Progress`の
  まま）。休憩が30分を超えると `#alerts` に警告。
- **✅ 完了**: Notion のステータスを `Done` に更新し、`Start Time` / `End Time` / `Actual Mins`
  （休憩除く）/ `Break Mins` を記録。見積もりとの乖離（既定 ±20%、`ACCURACY_TOLERANCE`で調整可）
  を PM トーンで指摘する。
- **⚠️ 相談**: スレッドでボトルネックの詳細を要求し、報告内容を Notion (`Bottleneck` /
  `PM Feedback`) に記録した上でClaudeが次の一手を指示する。
- **⏳ 延期**: 新しい締切日と理由の提出を要求。Claude が理由の正当性を判定し、正当と認められ
  日付も明確な場合のみ承認（`Due Date` 更新 + ステータス `Deferred`）。理由は正当だが日付が
  欠落している場合は日付のみ再提出を求める（却下ではなく保留）。承認時は `Scheduled Start` /
  `Time Block` をクリアし、稼働開始時刻の再宣言を求める（延期後に旧予定時刻のリマインドが
  誤って飛ぶことを防ぐため）。

### Notion 書き込みの一時障害への耐性

Notion API が一時的に失敗（429/5xx）した場合、429/5xxへの指数バックオフ（最大3回）を使い切っても
なお失敗した書き込みは `state.json` の `pending_writes` に保持し、2分間隔で自動リトライする
（バックオフ: 2→8→30→120→360分）。ユーザーの再投稿は不要。10回失敗した場合は `failed_writes` に
退避し `#alerts` に通知する。`validation_error` 等の恒久的エラーは再試行せず即座に失敗を返す。

## スケジューラ / バックグラウンドジョブ

`scheduler.py`（Notion専用）:

- **07:30**: `#daily-standup` に本日期日のタスク一覧とコミットメント宣言要求を投稿。
- **22:00**: `#daily-standup` に本日の消化率と未達タスクへの理由尋問を投稿（0件時は専用文言）。
- **15分毎**: 期日超過かつ未完了のタスクを検出し、`block_task()` 経由でステータスを `Blocked` に
  変更のうえ `#alerts` に警告を投稿（既にBlocked済みのタスクは二重通知しない）。

`agent.py`（`data/state.json` を扱うため agent.py 側で保有):

- **1分毎**: リマインド/追跡ジョブ(`reminders`)をポーリングし、期限が来たものを処理する。
- **2分毎**: `pending_writes` のフラッシュ。
- **15分毎**: 休憩30分超過の検知。
- **24時間毎**: `active` スレッド状態(30日超)・`processed_events`(TTL切れ)のGC、
  24時間以上放置されたタイマーの `abandoned` 化。
- **1分毎**: ヘルスチェック用ハートビートファイルの更新。

タイムゾーンは `.env` の `TIMEZONE`（既定値 `Asia/Tokyo`）で変更可能。

## 実装上の注意

- `data/state.json` にはスレッドごとの対話状態に加え、`timers` / `reminders` / `pending_writes` /
  `failed_writes` / `processed_events` の各セクションがフラットに永続化される。複数プロセスでの
  スケールアウトは想定していない（単一プロセス運用を前提）。
- Slackイベントの重複排除(`client_msg_id`)はインメモリLRUに加えて `processed_events` にも
  永続化しており、プロセス再起動をまたいだSlackの再送でも二重登録しない（TTL 1時間）。
- Notionへの書き込み(`create_task`/`update_status`等)はインスタンス単位の1本のロックで
  直列化しており、ボタン操作とスケジュールジョブが同時に同じタスクを更新しても片方が
  消えることはない。
- `create_task` がキューに積まれた場合、実際にはNotion側で作成に成功していたのに
  `pending_writes` から削除される前にプロセスが落ちるケースに備え、成功直後に
  `created_page_id` をチェックポイントとして書き込んでから削除する二段階コミットで
  再実行時の二重登録を防いでいる。
- `due_date` の無いタスクは朝会・夕会・期限超過巡回のいずれにも現れない「幽霊タスク」になる
  ため、`create_task` はdue_date必須(欠落時は `NotionTaskError`)。起動時にも既存の幽霊タスクが
  無いか検出し、あれば `#alerts` に通知する。
- スレッド履歴取得(`conversations_replies`)はページングして全件取得したうえで、LLMに渡すのは
  直近40件まで(トークン量の暴走防止)。40件を超えても確定しないスレッドは分解モードへ
  強制的に切り替わる。
