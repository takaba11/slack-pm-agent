# Claude Code 向け修正指示プロンプト（slack-pm-agent / 2026-08-31）

以下をそのまま Claude Code に貼って実行させてください。

---

このリポジトリ（`slack-pm-agent`）のコードレビューで見つかった不具合を修正してください。
2026-08-30 の実機動作確認で見つかった6件（F-1〜F-6）は既に修正済みです（`CHANGELOG_20260830.md` 参照）。
今回はその後のレビューで見つかった別の17件です。

## 進め方（厳守）

1. **まず再現・確認してから直す。** 以下の指摘はレビューによる推定を含みます。各項目について
   「本当にその経路が到達可能か」をコードを読んで確認し、可能なものは失敗を再現する
   テストを先に書いてください。**確認できなかった項目は直さず、その旨を報告**してください。
   誤検出だと判断した場合はその根拠を書いてください。
2. 行番号はヒントです。**関数名・シンボル名で探してください**（既に編集済みでズレています）。
3. 1項目ずつ「テスト追加 → 修正 → `python -m pytest -q` 全通過」を回してください。
   まとめて直してから一度だけテストする、はやめてください。
4. **既存の設計思想を壊さないこと。** 特に:
   - Done は恒久的な終端（`_validate_transition` の先頭ガード）
   - 全 Bot 出力は Block Kit 経由（`_post_llm_text` / `_render_llm_text`）
   - Notion 書き込みは「成功が確定してからローカル状態を変える」（`_complete_task_flow` の判断2-③）
   - 実測値と自己申告は `actual_source` で区別する。不明な値を 0 と断定しない
   - `pure.py` は I/O を持たない純粋関数層。`agent.py` から I/O を移さないこと
5. 既存テストが「今回直す挙動」を固定している場合は、テストを消さずに
   **意図の変更をコメントで説明したうえで書き換え**てください。
6. 完了後、`CHANGELOG_20260831.md` に F-1〜F-6 と同じ書式（症状 / 原因 / 修正）でまとめてください。

## 現状のテスト

`python -m pytest -q` は 232 passed / 3 failed。失敗3件は **G-17 が原因の時限爆弾**なので、
G-17 を最初に直せば全部緑になります。それ以外の失敗を新たに出さないでください。

---

# P0：データ損失・停止に直結（最優先）

## G-1. キューされた完了処理が永久に実行されず、書き込みキュー全体が停止する

- 場所: `agent.py` `_complete_task_flow` の `op, payload, execute = ("complete_task", ...)` と、
  `_execute_notion_op`
- 症状: `_execute_notion_op` が知っている op は
  `create_task / update_status / update_due_date / append_pm_feedback / update_scheduled_start /
  clear_schedule / record_completion` の7つで、**`complete_task` が無い**。末尾で
  `raise ValueError(f"未知のpending_write op: {op!r}")` する。
- 再現: 計測データのあるタスクで [完了] を押した瞬間に Notion が 503 を返す →
  `_write_or_queue` がキューに積み、ユーザーには「自動で再試行します」と表示 →
  2分後の `_flush_pending_writes` が `ValueError` を投げる。`_flush_pending_writes` は
  `NotionTaskError` しか捕捉していないため **ループごと中断**し、そのエントリは
  pop も failed_writes 送りもされない。以後2分ごとに同じ場所で死に続け、
  **その後ろに積まれた全ユーザーの全書き込みが永久にフラッシュされない**。
- 修正の方向: `_execute_notion_op` に `complete_task` を追加する。あわせて
  **未知の op を投げっぱなしにしない**こと（想定外 op は failed_writes へ退避して
  #alerts に通知し、キュー全体を止めない）。`_flush_pending_writes` のループは
  1エントリの例外で全体が止まらない構造にしてください。
- 併せて: `_execute_notion_op` の `record_completion` 分岐が `payload["actual_source"]` を
  渡しておらず、リプレイ時だけ Actual Source が空欄になります。これも直してください。
- テスト: `tests/test_pending_writes.py` は `update_status` しかフラッシュしていません。
  **全 op について「キュー → フラッシュ → 正しい Notion 呼び出し」を通す網羅テスト**と、
  未知 op がキュー全体を止めないテストを追加してください。

## G-2. リマインダの1件の例外で、起動不能ループ／全リマインダ停止になる

- 場所: `agent.py` `_process_due_reminders` / `_run_startup_reminder_sweep` /
  `_process_reminder_entry`、および `main()` が `socket_handler.start()` の**前**に
  `_run_startup_reminder_sweep` を呼んでいる箇所
- 症状: どちらのループも `_process_reminder_entry` を try/except で包んでおらず、
  `_process_reminder_entry` はエントリの pop を**最後**（`chat_postMessage` の後）に行う。
- 再現A（致命）: リマインダの向き先チャンネルがアーカイブ／削除される →
  起動時掃引で `SlackApiError(channel_not_found)` → `main()` から例外が抜けてプロセス終了 →
  Docker が再起動 → `state.json` から同じエントリが復元されて再び死ぬ。
  **Socket Mode に繋がる前に落ちるので、Slack から何をしても復旧できない。**
- 再現B: 起動後も同じエントリが毎分ループの先頭で例外を出し、**それ以降に積まれた
  リマインダ（開始通知・chase15・chase30）が二度と発火しない**。
- 修正の方向: エントリ単位で例外を捕捉し、失敗回数を数えて閾値超過で退避（または破棄）し、
  #alerts に通知する。ループは次のエントリへ進む。起動時掃引の失敗が `main()` を殺さないこと。

## G-3. 休憩中に完了すると「休憩0分」が実測として記録される

- 場所: `pure.py` `_timer_complete` / `_timer_abandon`
- 症状: `_timer_resume` は `paused_at` から経過を `break_secs` に積むが、
  `_timer_complete` は `entry.pop("paused_at", None)` するだけで**進行中の休憩を捨てる**。
- 再現: 10:00 着手 → 10:30 休憩 → 11:00 完了。`_timer_actual_mins()` = 30、
  `_timer_break_mins()` = **0**。`_complete_task_flow` はこれを `break_mins=0`,
  `actual_source="timer"` として Notion に書く。30分休んだのに「休憩ゼロ」と断定される。
- 重要: `complete_task` は `ACTION_ALLOWED_TIMER_STATES` に含まれない＝paused でも押せる設計であり、
  さらに 2026-08-30 の修正で**未着手カードからも完了できるようにした**ため、この経路の
  露出は上がっています。
- 設計原則との矛盾: `_timer_break_mins` 周辺のコメントが「不明な休憩は None であって 0 ではない」
  と明記しているのに、ここだけ 0 を書いています。
- 修正の方向: `_timer_complete` / `_timer_abandon` で `paused_at` があれば
  `(now - paused_at)` を `break_secs` に加算してから pop する。
- テスト: `tests/test_timer.py` は pause→**resume**→complete しか通していません。
  pause→complete、pause→abandon を追加してください。

## G-4. Notion 書き込みのリトライでタスクページが重複作成される

- 場所: `notion_task_client.py` `_call_with_retry`（リトライ対象 `{429,500,502,503,504}`）と
  `create_task` の `pages.create`
- 症状: `pages.create` は冪等でなく、Notion に idempotency key も無い。
  **Notion 側でページが作られた後に 502/504 が返る**と、リトライで実ページが最大4個できる。
  返るのは最後の id だけなので、残りは Slack から辿れない孤児になる。
- 影響: 孤児は `Status=Ready` + Due Date 付きで残り、朝会・夕会・期限巡回に毎回現れる。
  カードが無いので Slack 上から完了も削除もできない。
- 修正の方向: **`pages.create` はリトライしない**（明確に安全なのは読み取りと
  page_id 指定の更新のみ）。もしくは作成前に「同一 thread_ts の既存ページ」を検索して
  重複を検出する。どちらを採るか判断し、理由をコメントに残してください。
  `create_task` の二段階コミット（`created_page_id` チェックポイント）と整合させること。

## G-5. Notion のプロパティ名が変わると、何も書かずに「成功」を返す

- 場所: `notion_task_client.py` `update_status` / `complete_task` の
  `_filter_known_properties` 後の「全部消えたら warning して return」する分岐
- 症状: `return`（= `None`）は成功と区別できず、`_write_or_queue` はそのまま成功として扱う。
- 再現: Notion 側で "Status" 列をリネーム → [完了] を押す → 何も書かれない →
  ローカルのタイマーだけ `done` になり「✅ 完了を記録しました」＋精度レポートが出る。
  Notion 上では未完了のまま、しかもローカルが `done` なので
  `_validate_transition` が以後の操作を全部拒否する。**ログにしか痕跡が残らない。**
- 修正の方向: 書くべきプロパティが1つも残らなかった場合は `NotionTaskError` を投げる。
  同種の分岐が他のメソッドにも無いか横断確認してください。
- 関連: `validate_schema` はプロパティ**名**と select/status の**選択肢名**しか見ておらず、
  **型**を検証していません。"Status" が `status` 型ではなく `select` 型でも起動時チェックを
  通り、実行時に全ての書き込みとクエリが `validation_error` で落ちます。型検証を追加してください（G-16）。

---

# P1：黙って壊れる（優先度高）

## G-6. ネットワーク断が「バリデーションエラー」に分類され、キューされずに破棄される

- 場所: `pure.py` `_classify_notion_error`、`notion_task_client.py` の
  `except Exception` で `NotionTaskError` を投げている各所（`code` を渡していない）
- 症状: `_classify_notion_error` は `error.code` を見て、`None` は `"validation"` に落ちる。
  transport 例外（`httpx.ConnectError` / `ReadTimeout`）は `APIResponseError` ではないので
  `_call_with_retry` のリトライにも乗らない。
- 再現: 登録中にネットワークが切れる → `code=None` → `"validation"` 判定 →
  `_write_or_queue` が再送出 → `_clear_awaiting_on_registration_failure` が
  `pending_task` を破棄し、ユーザーには「Notion がデータを拒否しました」と表示。
  **同じ障害が HTTP 503 で来た場合はキューされて自動復旧する**のに、最も頻度の高い形だけ
  救済されない。書き込みキューが存在する理由そのものが機能していません。
- 修正の方向: 分類の既定を「一時的（＝キュー対象）」側に倒す。`code` が無い例外は
  transport 系として扱い、恒久的な拒否（`validation_error` / `object_not_found` 等）だけを
  明示的に "validation" とする。`NotionTaskError` を投げる箇所で原因例外の型を保持してください。

## G-7. 同じキーへの再キューが in-flight の書き込みとレースし、新しい内容が消える

- 場所: `agent.py` `_enqueue_pending_write`（`pending[write_id] = entry` で無条件上書き）、
  `_flush_pending_writes`（スナップショットを取り、ロック外で Notion I/O、その後 `write_id` で pop）
- 再現A: 締切を 09-01 に延期 → キュー → フラッシュが Notion 呼び出し中 →
  ユーザーが 09-10 に再延期 → これも失敗して**同じキー**で再キュー →
  in-flight の 09-01 が成功 → フラッシュがそのキーを pop し、**09-10 のエントリを削除**。
  Notion は誤った日付で確定し、ユーザーには「保持して再試行します」と伝えたまま実行されない。
- 再現B: `append_pm_feedback` は本来 append セマンティクスなのに
  `append_pm_feedback:{page_id}` で dedupe されるため、相談フィードバックと延期承認
  フィードバックが1件に潰れて**片方が永久に失われる**。
- 併せて: 再キュー時に `attempts` が 1 にリセットされ、`created_page_id`
  （二段階コミットのチェックポイント）も失われます。
- 修正の方向: (a) pop は「自分が実行したエントリと同一であること」を確認してから行う
  （世代カウンタ等）。(b) append 系は dedupe キーに内容ハッシュ等を含めて潰さない。
  (c) 再キュー時は `attempts` と `created_page_id` を引き継ぐ。

## G-8. 放置GCが、完了直後のタスクの Notion Status を Blocked で上書きする

- 場所: `agent.py` `_gc_long_running_timers`（スナップショット → ロック外で
  `standup_scheduler.block_task` → 再度ロックしてタイマー確認）、`scheduler.py` `block_task`
- 症状: `block_task` は現ステータスが既に `Blocked` の場合しかスキップせず、**`Done` を除外していない**。
- 再現: 24時間超の running タイマーを GC がスナップショット →
  その直後にユーザーが [完了] を押して `Status=Done` + 実績が書かれる →
  GC の `block_task` が `Done` を見て「Blocked ではない」と判断し **`Status=Blocked` を上書き**、
  #alerts に「Blocked に変更しました」と投稿。後段のロック内ガードは（既に done なので）
  タイマーを触らないため、**Notion の Blocked を戻す処理はどこにも無い**。
  実績付きの完了済みタスクが Blocked のまま毎日の巡回に現れ続けます。
- 修正の方向: `block_task` で `Done` を無条件にスキップする。加えて GC 側でも
  `block_task` を呼ぶ直前にタイマー状態を再確認してください。

## G-9. GC の対象外ステージが多く、スレッドが永久に無反応になる／state.json が増え続ける

- 場所: `agent.py` `_GC_TARGET_THREAD_STAGES = {"active", "completed"}`、`_gc_stale_timers`
  （`state in ("done","abandoned")` かつ `updated_at` 必須）、`failed_writes`（GC 無し）
- 実データで確認済み: 現行 `data/state.json` のスレッドエントリ8件のうち5件が
  GC 不能なステージ（`awaiting_start_time`×3 / `awaiting_approval`×1 / `collecting`×1）、
  timers 2件のうち1件が `state: None` かつ `updated_at` 無し。
- 最悪ケース: `_register_new_task` が `STATE[key] = {"stage": "pending_write", ...}` に
  置き換えて `pending_task` を捨てる。その書き込みが `PENDING_WRITE_MAX_ATTEMPTS` を
  使い切って `failed_writes` に落ちると、**そのスレッドキーを消す処理がどこにも無い**。
  以後 `on_message` はそのスレッドの全発言に 👀 を付けるだけで何も返さなくなり、
  ユーザーは登録もできず脱出もできず、説明も受けられません。
- 併せて: `on_consult` / `on_postpone` が書く `awaiting_*` エントリには `updated_at` が
  無いため、対象ステージを広げるだけでは救えません。
- 修正の方向: (a) 全ステージを期限付きで GC 対象にする（`expires_at` を必ず入れる）。
  (b) `STATE[key]` を書く全経路で `updated_at` を必ず入れる。
  (c) `failed_writes` にも保持期間を設ける。
  (d) `pending_write` が最終失敗したらスレッドキーを解放し、ユーザーに失敗を通知する。

## G-10. 書き込みキューのフラッシュが state_lock を握ったまま Slack API を叩く

- 場所: `agent.py` `_flush_pending_writes` の中の `client.chat_postMessage(channel=CHANNEL_ALERTS_ID, ...)`
  2箇所が `with state_lock():` の内側にある（他の Slack 投稿は全てロック外。
  `_check_long_breaks` と比較のこと）
- 再現: Notion 障害で複数エントリが同時にリトライ上限に達する → アラート投稿ごとに
  Slack 往復が発生し、429 やハングで最大 30 秒（SDK 既定タイムアウト）ロックを保持 →
  その間にユーザーが [着手] を押すと `_guard_button` / `on_start` がロック待ちで停止し、
  **Bolt の3秒 ack を落として Slack が再送**（G-11 と組み合わさって二重着手になる）。
- 修正の方向: 投稿対象をロック内で集めて、投稿自体はロック解放後に行う。

## G-11. WIP 制限が TOCTOU で、同時進行が2件通る

- 場所: `agent.py` `_guard_button` の `_find_wip_conflict` 呼び出しと、`on_start` の `_timer_start`
- 症状: `_find_wip_conflict` はロック内でスナップショットを取って**すぐ解放**し、その後
  `notion.get_task` を挟み、`on_start` が改めてロックを取って `_timer_start` する。
  check と act の間にロックが途切れている。
- 再現: `MAX_CONCURRENT_TASKS=1` でカードA・カードBの [着手] を同じ秒に押す
  （または G-10 で ack を落とした Slack の再送）。両方の Bolt スレッドが
  「running なし」を見て両方通り、running タイマーが2本になる。以後の衝突メッセージは
  列挙順で決まる任意の1件を指すようになります。
- 修正の方向: 着手の check-and-act を1つのロック区間にまとめる
  （Notion 参照が必要な部分は前段に出し、最終判定と `_timer_start` を不可分にする）。

## G-12. `_save_state` が fsync しておらず、tmp ファイルが漏れている

- 場所: `agent.py` `_save_state`
- 症状: `tmp_path = tmp.name` の代入が `with` ブロックの**内側**（`json.dump` の後）にあり、
  `json.dump` が例外を投げると `delete=False` の一時ファイルが孤児になる。
  `os.replace` の前に `flush()` / `os.fsync()` が無いため、docstring が主張する
  「クラッシュしても state.json が壊れない」が成立しない。
- 実データで確認済み: `data/tmp7j_lclm2.tmp`（8/29）と `data/tmpogt47ofa.tmp`（8/20）が
  **どちらも完全な有効 JSON**。`os.replace` が実行されずに漏れた証拠です。10日で2件。
- 併せて: `_graceful_shutdown` の `sched.shutdown(wait=True)` にタイムアウトが無く、
  ジョブが Notion/Slack 呼び出しで止まっていると Docker の 10 秒猶予を超えて SIGKILL され、
  まさに `_save_state` の途中で殺されます。
- 修正の方向: `flush()` + `os.fsync()` してから `os.replace`。例外時は tmp を確実に削除。
  起動時に残っている `*.tmp` を掃除する。`shutdown(wait=True)` にタイムアウトを設ける。

---

# P2：表示・入力検証

## G-13. `to_slack_mrkdwn` がコードブロックを壊し、`#` が次の行を吸う

- 場所: `pure.py` `to_slack_mrkdwn` / `_HEADER_MD_RE = r"^#{1,6}\s*(.+)$"`
- 確認済みの実害:
  - ```` ```bash\n# deploy to prod\ngit push --force\n``` ```` →
    `# ` が消えて `*deploy to prod*` になる。**ユーザーがコピペするコードブロックの中に
    アスタリスクが混入し、コメント行がコマンドに化ける。**
  - `"#\n次の行が吸収される\n三行目"` → `\s*` が改行を食い、**行が1つ消えて結合される**。
  - `"#4 の件は明日対応します"` → `*4 の件は明日対応します*`（issue 番号参照が壊れる）
  - `[見積もり根拠](https://example.com/a)` は未変換のまま。Slack は `<url|text>` 形式が必要。
- 修正の方向: フェンス（``` ）の内側を変換対象から除外する。`_HEADER_MD_RE` は
  `#` の後に空白を必須にし、改行を跨がないようにする（`[^\S\n]*` 等）。リンク記法も変換する。

## G-14. `split_body_and_detail` が構造の途中で切り、3000字超で投稿ごと失敗する

- 場所: `pure.py` `split_body_and_detail`、`agent.py` `_render_llm_text` の context ブロック
- 確認済み: 3行目でコードフェンスが開く6行の応答を渡すと、body 側に閉じない ```` ``` ````
  が残り、detail 側は開始記号を失った本文＋余った閉じ記号になる。
- さらに: `detail` に長さ上限が無い。Slack の context ブロック要素は最大 3000 文字で、
  超えると `chat_postMessage` が `invalid_blocks` を投げる。`_post_llm_text` に例外処理が
  無いため、**ユーザーには何も返らない**（サイレント無反応）。
- 修正の方向: フェンス／リストの途中で切らない。detail を 3000 文字で切り詰める。
  `_post_llm_text` にフォールバック（プレーンテキスト投稿）を入れる。

## G-15. 完了報告・見積もりモーダルの分数に上限が無く、ack 後に落ちて無言で失敗する

- 場所: `pure.py` `validate_completion_modal_fields` / `validate_task_modal_fields`、
  `agent.py` `on_complete_modal_submit`
- 症状: `<= 0` しか弾いていない。`actual_mins="99999999999999999999"` は検証を通過し、
  `_complete_task_flow` の `now - timedelta(minutes=actual_mins_override)` が
  `OverflowError` になる。`on_complete_modal_submit` は既に `ack()` 済みで、かつ
  `_safe_button_handler` で包まれていないため、**モーダルは正常に閉じ、タスクは完了せず、
  エラーも表示されない**。
- 修正の方向: 現実的な上限（例: 実作業 ≤ 24時間、休憩 ≤ 24時間、見積もり ≤ 数日）を
  バリデータに入れてモーダル内エラーとして返す。あわせて
  `on_complete_modal_submit` を `_safe_button_handler` 相当で保護する
  （view submission は body の形が違うので、専用の安全網が必要かどうか判断すること）。

## G-16. `validate_schema` がプロパティの型を検証していない

→ G-5 の「関連」に記載。同時に対応してください。

## G-17. テストに時限爆弾がある（**最初に直す**）

- 場所: `tests/test_phase1.py` の `_base_pending_task()` が `"due_date": "2026-08-30"` を固定。
  一方テスト側は `datetime.now(TZ) + timedelta(hours=2)` のように**現在時刻**を使う。
- 症状: 実行時刻が 22:00 を過ぎると `now + 2h` が翌日になり、締切超過として弾かれる。
  日付が 8/30 を過ぎれば常に失敗する。現在3件が失敗中:
  - `test_awaiting_start_time_cleared_on_registration_success`
  - `test_awaiting_start_time_cleared_on_registration_exception`
  - `test_past_start_time_accepted_as_already_started`
- 修正の方向: `due_date` を実行時刻から算出する（例: 翌日）か、`freezegun` で時刻を固定する
  （`tests/test_reminders.py` が既に `freeze_time` を使っています）。
  **他のテストにも同種の固定日付が無いか横断確認**してください。

---

## 最後に報告してほしいこと

- 各項目について「修正した / 誤検出だった（根拠） / 判断保留（理由）」
- 追加・変更したテストの一覧と、`python -m pytest -q` の最終結果
- 修正の結果として**意図的に変えた既存の挙動**（既存テストを書き換えた箇所）
- 今回の範囲外だが気づいた問題があれば、修正せずに列挙だけしてください
