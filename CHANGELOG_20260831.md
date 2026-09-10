# 2026-08-31 コードレビューを受けた修正

2026-08-30 の実機動作確認で見つかった6件（F-1〜F-6、`CHANGELOG_20260830.md`）の後、
コードレビューで見つかった17件（G-1〜G-17）に対する修正。
修正対象は `agent.py` / `pure.py` / `notion_task_client.py` / `scheduler.py` と回帰テスト。

全17件のうち **16件を修正、1件（G-10）は同一ブロックの修正で解消済みのため回帰テストのみ追加**。
誤検出はなし。全項目について、修正前に失敗する再現テストを書いてから修正した。

テスト: 235 → **352 passed**（新規117件）。

---

## G-17: テストに時限爆弾があった（最初に修正）

**症状** `python -m pytest` が 232 passed / 3 failed。実行日が 2026-08-30 を過ぎると
常に失敗し、それ以前でも 22:00 以降は失敗する状態だった。

**原因** `tests/test_phase1.py` の `_base_pending_task()` が `due_date` を
`"2026-08-30"` に固定する一方、テスト側は `datetime.now(TZ) + timedelta(hours=2)` で
開始時刻を作っていた。開始時刻がその固定日付を追い越すと
`_validate_start_datetime` の締切超過判定で弾かれる。

**修正** 締切を実行時刻から算出する（`now + 2日`）。横断確認の結果、
`tests/test_phase2_display.py` にも同種の固定日付が3箇所あったため
`_due_date_days_ahead()` ヘルパで同様に修正。
`tests/test_phase3_modal.py` の固定日付は `due_date` を開始時刻から導出しているため
時限爆弾ではないことを確認済み（変更なし）。

---

## G-1: キューされた完了処理が永久に実行されず、書き込みキュー全体が停止する（P0）

**症状** 計測データのあるタスクで [完了] を押した瞬間に Notion が 503 を返すと、
以後 2分ごとに同じ場所で例外が出続け、その後ろに積まれた全ユーザーの全書き込みが
永久にフラッシュされなくなる。

**原因** `_execute_notion_op` が知っている op に `complete_task` が無く、末尾の
`raise ValueError(f"未知のpending_write op: {op!r}")` に落ちる。`_flush_pending_writes`
は `NotionTaskError` しか捕捉していないため、ループごと中断してそのエントリは
pop も failed_writes 送りもされない。

**修正**
- `_execute_notion_op` に `complete_task` 分岐を追加
- `record_completion` 分岐が `actual_source` を渡しておらず、リプレイ時だけ
  Actual Source が空欄になっていたのを修正（キーワード渡しに統一）
- 同種の取りこぼしとして `create_task` 分岐が `status` を渡しておらず、過去開始時刻で
  積まれたタスクがリプレイ時だけ `Ready` に戻っていたのも修正
- `_quarantine_pending_write()` を追加。想定外の例外は failed_writes へ退避して
  #alerts に通知し、キュー全体を止めない
- `_flush_pending_writes` のループを、1エントリの例外（成功後処理の失敗を含む）で
  全体が止まらない構造に変更

**テスト** `tests/test_pending_write_ops.py`（全 op のリプレイ網羅、未知 op が
キューを止めないこと、`_write_or_queue` に渡す op 名がすべてリプレイ可能なことの
ソース走査）。

---

## G-2: リマインダの1件の例外で、起動不能ループ／全リマインダ停止になる（P0）

**症状** リマインダの向き先チャンネルがアーカイブ／削除されると、起動時掃引で
`SlackApiError(channel_not_found)` が `main()` まで抜けてプロセスが終了する。
Docker が再起動しても `state.json` から同じエントリが復元されて再び死ぬ。
Socket Mode に繋がる前に落ちるため、Slack から何をしても復旧できない。

**原因** `_process_due_reminders` / `_run_startup_reminder_sweep` のどちらも
`_process_reminder_entry` を try/except で包んでおらず、`_process_reminder_entry` は
エントリの pop を最後（`chat_postMessage` の後）に行う。

**修正**
- 両ループでエントリ単位に例外を捕捉し、次のエントリへ進む
- `_handle_reminder_failure()` を追加。失敗回数を数え、`_REMINDER_MAX_FAILURES`（3回）
  を超えたら `failed_reminders` へ退避して #alerts に通知する
- 閾値未満では退避せず、次回に再試行する（一時的な失敗でリマインダを失わない）

**テスト** `tests/test_reminder_resilience.py`

---

## G-3: 休憩中に完了すると「休憩0分」が実測として記録される（P0）

**症状** 10:00 着手 → 10:30 休憩 → 11:00 完了で、`Actual Mins=30` / `Break Mins=0` /
`Actual Source=timer` として Notion に書かれる。30分休んだのに「休憩ゼロ」と断定される。

**原因** `_timer_resume` は `paused_at` からの経過を `break_secs` に積むが、
`_timer_complete` / `_timer_abandon` は `entry.pop("paused_at", None)` するだけで
進行中の休憩を捨てていた。`complete_task` は `ACTION_ALLOWED_TIMER_STATES` に
含まれない＝paused でも押せる設計であり、さらに 2026-08-30 の修正で未着手カードからも
完了できるようにしたため、この経路の露出は上がっていた。

「不明な休憩は None であって 0 ではない」という設計原則にも反していた。

**修正** `_settle_in_progress_break()` を追加し、`_timer_complete` /
`_timer_abandon` の両方で `paused_at` があれば `(now - paused_at)` を `break_secs` に
加算してから pop する。放置GC（`_timer_abandon`）では進行中の"作業"は従来どおり破棄し、
進行中の"休憩"だけを確定させる。

**テスト** `tests/test_timer.py` に pause→complete / pause→abandon /
既存休憩への加算 / running のまま完了（回帰防止）を追加。

---

## G-4: Notion 書き込みのリトライでタスクページが重複作成される（P0）

**症状** Notion 側でページが作られた後に 502/504 が返ると、リトライで実ページが
最大4個できる。返るのは最後の id だけなので、残りは Slack から辿れない孤児になる
（`Status=Ready` + Due Date 付きで残り、朝会・夕会・期限巡回に毎回現れるが、
カードが無いので Slack 上から完了も削除もできない）。

**原因** `_call_with_retry` が 429/5xx を一律リトライするが、`pages.create` は
冪等でなく Notion に idempotency key も無い。

**修正・判断** 「リトライしない」を採った（`_call_no_retry()` を新設し `create_task`
から使う）。理由は `notion_task_client._call_no_retry` の docstring に記載:

- 「作成前に同一 thread_ts の既存ページを検索して重複検出する」案は、Notion スキーマに
  Slack の thread_ts を保持するプロパティが無いため現状では実装できない。タスク名での
  照合は同名タスクの正当な二重登録を誤ってブロックする
- リトライを止めても例外の `code` は保持されるため、`_classify_notion_error` は従来どおり
  "queue" に分類し pending_writes 経由で再試行される。その再試行も重複を生みうるが、
  `create_task` の二段階コミット（`created_page_id` チェックポイント）が「成功したのに
  pop できずに死んだ」ケースを吸収する。1回の呼び出しで最大4ページ作る現状よりは被害が小さい

**残課題（要承認）** 完全な冪等化には Notion スキーマへの `Slack Thread`（text）追加が
必要。スキーマ変更にあたるため未実施。

**テスト** `tests/test_notion_idempotency.py`（create は全リトライ可能ステータスで
1回しか呼ばれないこと、キュー対象としての分類は維持されること、page_id 指定の更新は
従来どおりリトライすること）。

---

## G-5: Notion のプロパティ名が変わると、何も書かずに「成功」を返す（P0）

**症状** Notion 側で "Status" 列をリネームすると、[完了] 押下で何も書かれないのに
ローカルのタイマーだけ `done` になり「✅ 完了を記録しました」＋精度レポートが出る。
Notion 上では未完了のまま、しかもローカルが `done` なので `_validate_transition` が
以後の操作を全部拒否する。ログにしか痕跡が残らない。

**原因** `_filter_known_properties` で書くべきプロパティが全部消えた場合、各メソッドが
warning を出して `return`（=None）していた。None は成功と区別できず、`_write_or_queue`
はそのまま成功として扱う。

**修正** 該当する8メソッド（`update_status` / `update_due_date` / `update_bottleneck` /
`record_completion` / `complete_task` / `update_scheduled_start` / `clear_schedule` /
`append_pm_feedback`）で `NotionTaskError` を送出するよう変更。
必要なプロパティが1つでも残っていれば従来どおり書き込む（過剰な厳格化はしない）。

**テスト** `tests/test_notion_schema_guard.py`

---

## G-16: `validate_schema` がプロパティの型を検証していない（G-5 関連）

**症状** "Status" が `status` 型ではなく `select` 型でも起動時チェックを通り、
実行時に全ての書き込みとクエリが `validation_error` で落ちる。原因が分かるのが本番稼働後になる。

**修正** `EXPECTED_PROPERTY_TYPES`（全16プロパティの期待型）を追加し、
`validate_schema` で型の一致も検証する。従来どおり例外にはせず、警告として
issues に積む（起動は継続する）。

**テスト** `tests/test_notion_schema_guard.py` の型検証セクション。

---

## G-6: ネットワーク断が「バリデーションエラー」に分類され、キューされずに破棄される（P1）

**症状** 登録中にネットワークが切れると `pending_task` ごと破棄され、ユーザーには
「Notion がデータを拒否しました」と表示される。同じ障害が HTTP 503 で来た場合は
キューされて自動復旧するのに、最も頻度の高い形だけ救済されない。

**原因** transport 例外（`httpx.ConnectError` / `ReadTimeout`）は `APIResponseError`
ではないため `code=None` の `NotionTaskError` に包まれ、`_classify_notion_error` が
"validation" に落とす。`_call_with_retry` のリトライ対象にも入っていなかった。

**修正・判断** 指示にあった「分類の既定を一時的（キュー対象）側に倒す」案は採らなかった。
`code=None` には transport 例外だけでなく、ローカルで検出する恒久的な拒否
（見積もりが数値でない / due_date 未指定 / プロパティがスキーマに無い）も含まれており、
既定を反転させるとそれらがリトライ上限まで再試行され続けるため。代わりに:

- `pure.TRANSPORT_NOTION_CODE`（`"transport_error"`）を追加し `QUEUEABLE_NOTION_CODES` に含める
- `notion_task_client._transport_error_code()` を追加し、`httpx.HTTPError` 由来の例外に
  このコードを付ける（該当12箇所）。原因例外の型もメッセージに残す
- `_call_with_retry` に `httpx.HTTPError` のリトライを追加。G-4 で非冪等な
  `pages.create` を `_call_no_retry` に分離済みのため、この再試行は安全

**テスト** `tests/test_transport_error_classification.py`

---

## G-7: 同じキーへの再キューが in-flight の書き込みとレースし、新しい内容が消える（P1）

**症状**
- (A) 締切を 09-01 に延期 → キュー → フラッシュが Notion 呼び出し中 → 09-10 に再延期 →
  同じキーで再キュー → in-flight の 09-01 が成功 → フラッシュがそのキーを pop し、
  09-10 のエントリを削除。Notion は誤った日付で確定し、ユーザーには「保持して再試行します」と
  伝えたまま実行されない
- (B) `append_pm_feedback` が `page_id` だけで dedupe され、相談フィードバックと
  延期承認フィードバックが1件に潰れて片方が永久に失われる
- 再キュー時に `attempts` が 1 にリセットされ、`created_page_id` も失われる

**修正**
- (a) `_enqueue_pending_write` が上書き時に `generation` を進め、`_flush_pending_writes` は
  pop 前に世代を照合する。世代が進んでいたら「自分が実行したエントリではない」ため pop しない
- (b) `_pending_write_key` で追記セマンティクスの op（`append_pm_feedback`）は内容の
  SHA-256 先頭12桁をキーに含める。完全に同一の内容の再キューは従来どおり1件に潰す
- (c) 再キュー時に `attempts` / `created_page_id` / `reminder_job_id` / `created_at` を引き継ぐ

**テスト** `tests/test_pending_write_race.py`

---

## G-8: 放置GCが、完了直後のタスクの Notion Status を Blocked で上書きする（P1）

**症状** 24時間超の running タイマーを GC がスナップショットした直後にユーザーが
[完了] を押すと、GC の `block_task` が `Status=Blocked` を上書きし、#alerts に
「Blocked に変更しました」と投稿する。Notion の Blocked を戻す処理はどこにも無く、
実績付きの完了済みタスクが Blocked のまま毎日の巡回に現れ続ける。

**原因** `block_task` が現ステータスの `Blocked` しかスキップせず、`Done` を除外していない。
「Done は恒久的な終端」という設計原則（`_validate_transition` の先頭ガード）に反していた。

**修正**
- `scheduler.block_task` で `Done` を無条件にスキップする
- `_gc_long_running_timers` でも `block_task` を呼ぶ直前にタイマー状態を再確認する（二重の防御）

**テスト** `tests/test_block_task_guard.py`

---

## G-9: GC の対象外ステージが多く、スレッドが永久に無反応になる／state.json が増え続ける（P1）

**症状** 実データの `data/state.json` でスレッドエントリ8件のうち5件が GC 不能な
ステージ（`awaiting_start_time`×3 / `awaiting_approval`×1 / `collecting`×1）、
timers 2件のうち1件が `state: None` かつ `updated_at` 無しだった。

最悪ケース: `_register_new_task` が `STATE[key]` を `{"stage": "pending_write"}` に
置き換えて `pending_task` を捨てる。その書き込みが `failed_writes` に落ちると、
そのスレッドキーを消す処理がどこにも無い。以後 `on_message` はそのスレッドの全発言に
👀 を付けるだけで何も返さなくなり、ユーザーは登録もできず脱出もできず、説明も受けられない。

**修正**
- (a) `_gc_stale_active_entries` の対象を全ステージに広げる（`_GC_TARGET_THREAD_STAGES`
  による限定を廃止）
- (b) `on_consult` / `on_postpone` が書く `awaiting_*` エントリに `updated_at` を追加。
  既に残っている `updated_at` 無しエントリも回収できるよう、GC 側でも「基準時刻不明＝回収対象」として扱う
- (c) `_gc_failed_writes()` を追加（`_FAILED_WRITE_MAX_AGE_DAYS = 30`）
- (d) `_release_thread_after_failed_write()` を追加。`create_task` が最終的に失敗したら
  `pending_write` ステージのスレッドキーを解放し、ユーザーに失敗を通知する
- `_gc_stale_timers` を「running/paused 以外」を対象にし、`updated_at` 欠落エントリも回収する

**テスト** `tests/test_state_gc.py`（全ステージのGC、`STATE[key]` を書く全経路が
`updated_at` を含むことの ast 走査、failed_writes の保持期間、スレッド解放）。

---

## G-10: 書き込みキューのフラッシュが state_lock を握ったまま Slack API を叩く（P1）

**症状** Notion 障害で複数エントリが同時にリトライ上限に達すると、アラート投稿ごとに
Slack 往復が発生し、429 やハングで最大30秒ロックを保持する。その間にユーザーが [着手] を
押すと `_guard_button` / `on_start` がロック待ちで停止し、Bolt の3秒 ack を落として
Slack が再送する（G-11 と組み合わさって二重着手になる）。

**修正** G-9(d) と同じ `except NotionTaskError` ブロックの修正で解消した。
投稿内容（`alert_text`）と処理結果（`gave_up`）をロック内で組み立て、
Slack 投稿とスレッド解放はロック解放後に行う構造に変更。

**テスト** `tests/test_no_slack_io_under_lock.py`。ast で `with state_lock():` の内側の
Slack メソッド呼び出しを検出する。検査自体が機能していることの確認テストも同梱
（常に緑になる事故の防止）。

---

## G-11: WIP 制限が TOCTOU で、同時進行が2件通る（P1）

**症状** `MAX_CONCURRENT_TASKS=1` でカードA・カードBの [着手] を同じ秒に押すと、
両方の Bolt スレッドが「running なし」を見て両方通り、running タイマーが2本になる。

**原因** `_find_wip_conflict` はロック内でスナップショットを取ってすぐ解放し、その後
`notion.get_task` を挟み、`on_start` が改めてロックを取って `_timer_start` する。
check と act の間でロックが途切れている。

**修正**
- `_claim_wip_slot()` を追加。WIP枠の最終判定と `_timer_start` を1つのロック区間で
  不可分に行う（ロック内では Notion に問い合わせない — G-10 と同じ理由）
- `_release_wip_claim()` を追加。Notion 書き込みが失敗/キュー投入されたら確保を戻す
- `on_start` を「確保 → Notion書き込み → 確定（失敗時は確保を戻す）」の順序に変更。
  `_guard_button` 内の `_find_wip_conflict`（Notion確認と期限切れタイマー回収を伴う）は
  事前チェックとして残す

**テスト** `tests/test_wip_toctou.py`（Notion 書き込み中に別スレッドの [着手] が
割り込む再入テストを含む）。

---

## G-12: `_save_state` が fsync しておらず、tmp ファイルが漏れている（P1）

**症状** 実データに `data/tmp7j_lclm2.tmp`（8/29）と `data/tmpogt47ofa.tmp`（8/20）が
どちらも完全な有効 JSON の状態で残っていた（`os.replace` が実行されずに漏れた証拠）。10日で2件。

**原因**
- `tmp_path = tmp.name` の代入が `with` ブロックの内側（`json.dump` の後）にあり、
  `json.dump` が例外を投げると `delete=False` の一時ファイルが孤児になる
- `os.replace` の前に `flush()` / `os.fsync()` が無く、docstring が主張する
  「クラッシュしても state.json が壊れない」が成立しない

**修正**
- 一時ファイル名を先に確保し、`try/finally` で失敗時に確実に削除する
- `flush()` + `os.fsync()` してから `os.replace`
- `_cleanup_orphan_state_tmp_files()` を追加し、起動時に残っている `*.tmp` を掃除する
- `_graceful_shutdown` の `sched.shutdown(wait=True)` を別スレッド＋タイムアウト
  （`_SHUTDOWN_WAIT_SECONDS = 15.0`、docker-compose の `stop_grace_period: 30s` の内側）で
  待つよう変更。ジョブがハングしても state 保存まで到達する

**テスト** `tests/test_save_state_durability.py`

---

## G-13: `to_slack_mrkdwn` がコードブロックを壊し、`#` が次の行を吸う（P2）

**症状**（すべて再現確認済み）
- ` ```bash / # deploy to prod / git push --force / ``` ` → `# ` が消えて
  `*deploy to prod*` になる。ユーザーがコピペするコードブロックにアスタリスクが混入し、
  コメント行がコマンドに化ける
- `"#\n次の行が吸収される\n三行目"` → `\s*` が改行を食い、行が1つ消えて結合される
- `"#4 の件は明日対応します"` → `*4 の件は明日対応します*`（issue 番号参照が壊れる）
- `[見積もり根拠](https://example.com/a)` は未変換のまま（Slack は `<url|text>` 形式が必要）

**修正**
- `_CODE_FENCE_SPLIT_RE` でフェンスを捕獲付き分割し、内側は一切変換しない
- `_HEADER_MD_RE` を `^#{1,6}[^\S\n]+(\S[^\n]*)$` に変更（`#` の後に改行以外の空白を必須、
  行内で完結）
- `_LINK_MD_RE` を追加し `[text](url)` → `<url|text>` に変換（フェンス内は対象外）

**テスト** `tests/test_mrkdwn_conversion.py`

---

## G-14: `split_body_and_detail` が構造の途中で切り、3000字超で投稿ごと失敗する（P2）

**症状** 3行目でコードフェンスが開く応答を渡すと、body 側に閉じない ``` が残り、
detail 側は開始記号を失った本文になる。さらに `detail` に長さ上限が無く、Slack の
context ブロック要素上限（3000文字）を超えると `chat_postMessage` が `invalid_blocks` を
投げ、`_post_llm_text` に例外処理が無いためユーザーには何も返らない（サイレント無反応）。

**修正**
- `_fence_safe_split_index()` を追加。max_lines 時点でフェンスが開いていれば、
  その閉じ位置まで body に含める
- `detail` を `SLACK_CONTEXT_TEXT_MAX_CHARS`（3000）で切り詰める（末尾に「…(以下省略)」）
- `_post_llm_text` に例外処理を追加し、Block Kit 送信が失敗したらプレーンテキストで再送する

**テスト** `tests/test_mrkdwn_conversion.py`

---

## G-15: 完了報告・見積もりモーダルの分数に上限が無く、ack 後に落ちて無言で失敗する（P2）

**症状** `actual_mins="99999999999999999999"` は検証を通過し、`_complete_task_flow` の
`now - timedelta(minutes=actual_mins_override)` が `OverflowError` になる。
`on_complete_modal_submit` は既に `ack()` 済みで、かつ `_safe_button_handler` で
包まれていないため、モーダルは正常に閉じ、タスクは完了せず、エラーも表示されない。

**修正**
- `MAX_ACTUAL_MINS`（24時間）/ `MAX_BREAK_MINS`（24時間）/ `MAX_ESTIMATED_MINS`（30日）を
  追加し、各バリデータでモーダル内エラーとして返す
- `_safe_view_handler` を新設し `on_task_modal_submit` / `on_complete_modal_submit` に適用。
  view submission の body はボタンと形が違う（`channel` も `message` も無い）ため
  `_safe_button_handler` は流用できず、`private_metadata` からチャンネルを引く専用の安全網にした

**テスト** `tests/test_modal_bounds.py`

---

## 意図的に変更した既存の挙動

| 変更 | 理由 |
|---|---|
| `create_task` が `_call_with_retry` ではなく `_call_no_retry` を経由 | G-4。`tests/test_phase3.py::test_create_task_tolerates_none_estimated_mins_defensively` のスタブ先を追随させた（テストの主旨は不変、コメントで説明済み） |
| Notion 書き込み系8メソッドがプロパティ全消失時に例外を投げる（旧: 黙って None を返す） | G-5 |
| `_gc_stale_active_entries` が全ステージを対象にする（旧: active/completed のみ） | G-9 |
| `_gc_stale_timers` が running/paused 以外を対象にする（旧: done/abandoned のみ） | G-9 |
| `append_pm_feedback` の dedupe キーに内容ハッシュを含める | G-7(b) |
| `on_start` が「WIP確保 → Notion書き込み → 確定」の順序になる | G-11 |
| `_timer_complete` / `_timer_abandon` が進行中の休憩を break_secs に加算する | G-3 |

---

## 今回の範囲外だが気づいた問題（未修正・列挙のみ）

1. **テストが実ネットワークを叩いている**
   `NotionTaskClient.__init__` は `data_source_id` 未指定時に `_discover_data_source_id()` で
   実 HTTP リクエストを飛ばす。`tests/test_addendum34.py` / `test_phase2.py` / `test_phase3.py` が
   これに該当し、1件あたり約1秒かかる（オフライン環境では失敗しうる）。
   今回追加したテストは `data_source_id="ds-dummy"` を渡して回避し、クライアントを
   モジュール内で使い回すようにした（28秒 → 3.3秒）。既存テストは未変更。

2. **`Actual Source` / `Slack Thread` のスキーマ未追加**
   `Actual Source`（Select: timer/self_report）は Notion UI 側での追加待ち。
   G-4 の完全な冪等化には `Slack Thread`（text）の追加が必要（要承認）。

3. **`_process_reminder_entry` の chase15/chase30 が `page_id=None` を許容する経路**
   `create_task` がキュー中のリマインダは `page_id=None` で先行登録される。
   `chase30` は `page_id is not None` をガードしているが、この状態が長引いた場合の
   挙動（Blocked 化されないまま通知だけ繰り返す）は未検証。

4. **`_find_schedule_conflict` が pending_writes 内の `create_task` を走査するが、
   `failed_writes` に落ちた分は考慮しない**
   失敗した登録の時間帯が永久に予約されたままにはならないので実害は小さいが、
   逆に「失敗したのに衝突判定に残り続ける」ケースは無い（pop されるため）ことを確認済み。

5. **`docker-compose.yml` の `stop_grace_period: 30s` と `_SHUTDOWN_WAIT_SECONDS: 15s` の関係**
   スケジューラ停止に15秒、その後の state 保存と Socket Mode クローズに残り15秒を
   見込んでいる。ジョブが長時間化した場合の実測は未取得。
