# 状態機械の棚卸し(Phase 0)

作成日: 2026-08-25
対象: `agent.py` / `pure.py`
根拠: ソースコード読解 + `tests/test_regression_20260822.py` での実行確認

このドキュメントは3種類の独立した状態を扱う。**これらは互いに単一のソースを共有して
いない**(1-Cが指摘する「状態のソース二重化」の実体)。

1. 会話ステージ — `STATE[_key(channel, thread_ts)]["stage"]`(スレッド単位、agent.py管理)
2. タイマー状態 — `STATE["timers"][page_id]["state"]`(タスク単位、agent.py管理)
3. Notion Status — Notion側のタスクDBの`Status`プロパティ(真実源のつもりだが、書き込み
   が同期されているとは限らない)

カード描画は (2) タイマー状態のみを参照する(`build_task_card`/`_timer_status_line`)。
未着手リマインダの抑止判定は (3) Notion Status を都度re-fetchして判定する
(`_process_reminder_entry`)。**両者は独立に読まれており、突き合わせる仕組みがない。**
R-05で確認した通り、(3)の取得自体が失敗した場合にfail-open(未着手として扱う)になる
ため、(2)が「作業中」を示していても(3)の取得失敗ひとつで矛盾した通知が飛ぶ。

---

## 1. 会話ステージ(`STATE[key]["stage"]`)

`on_message`(agent.py:1772)がこの値だけを見てハンドラを振り分ける。**メッセージの
内容(意図)は一切見ない** — これがPhase 1-Aで解消すべきデッドロックの根本原因。

| ステージ | 入る条件 | 出る条件 | 出られないケース / デッドロック候補 |
|---|---|---|---|
| (未設定) | スレッド新規 / `STATE[key]`が存在しない | `handle_task_collection`が呼ばれ、`is_ready`次第で`collecting`または`awaiting_start_time`へ | なし(必ず遷移する) |
| `collecting` | `handle_task_collection`で5項目未確定(`is_ready=False`)。または40往復超過で`_handle_decomposition_mode`からリセットされた直後 | 5項目確定で`awaiting_start_time`へ。または`clarify_count`/履歴上限超過で分解モードを経て自己ループ | 直接のデッドロックはないが、ユーザーがLLMの要求に応え続けない限り抜けられない(仕様通り) |
| **`awaiting_start_time`** | (a) `handle_task_collection`で5項目確定直後(新規、`existing_page_id`なし)。(b) `handle_postpone_reply`で延期承認直後(**Notion登録は既に完了済み**、`existing_page_id`あり) | `StartTimeExtraction.is_confirmed=True` かつ `_validate_start_datetime`が却下しない場合のみ`active`(または既存ページ更新)へ | **★デッドロック候補**: `_validate_start_datetime`は`start_dt <= now`を無条件に却下する(pure.py:460)。LLMが「完了」「実作業時間◯分」等の非開始時刻的な入力から過去日時を誤抽出し続けると、`awaiting_start_time`に無期限に留まる。`on_message`はステージのみで振り分けるため、ユーザーの真の意図(完了・実績報告・取消)を無視して常に`handle_start_time_reply`に固定で渡される。**取消/タイムアウト手段が存在しない**(R-01/R-02/R-03の対象) |
| `awaiting_bottleneck` | `on_consult`(⚠️相談ボタン) | `handle_bottleneck_reply`が入力内容を問わず必ず`active`に戻す | なし(1メッセージで必ず抜けられる) |
| `awaiting_postpone` | `on_postpone`(⏳延期ボタン) | `PostponeJudgement.is_legitimate=True`かつ`new_due_date`ありなら`awaiting_start_time`へ(締切更新+`Deferred`化)。理由正当だが日付欠落、または理由不当なら**ステージは変化せず留まる** | **★デッドロック候補**: LLMが継続して`is_legitimate=False`と判定し続ける限り抜け出せない。取消手段が無い(1-Aで`awaiting_*`共通の取消対象に含めるべき) |
| `pending_write` | `handle_start_time_reply`で`create_task`が`_QUEUED`(Notion書き込みリトライ待ち) | `_flush_pending_writes`→`_handle_pending_write_success`成功で`active`へ | 恒久的に書き込みが失敗し続けるケースは未検証(範囲外)。このステージ中のテキストは常に👀のみで無視される |
| `active` | `handle_start_time_reply`成功時、または`_handle_pending_write_success`成功時 | `on_complete`成功で`completed`へ。`consult`/`postpone`ボタンで`awaiting_*`へ。`pause`/`resume`はステージ不変(タイマー状態のみ変化) | **★デッドロック候補**: `active`中のテキストメッセージは常に無視される(「カード上のボタンで操作してください」を一度だけ案内して以降沈黙)。意図分類がここでも優先されるべき(完了・実績報告の宣言をテキストで行おうとしても届かない) |
| `completed` (tombstone) | `on_complete`成功時 | 終端。以降のテキストは👀+初回のみ案内、`handle_task_collection`には二度と入らない(二重登録防止、R-3) | 意図的な終端。問題なし |

### 完了処理自体の非対称性(R-04で確認)

`on_complete`(agent.py:2052)は2回Notionへ書き込む:

1. `update_status(page_id, STATUS_DONE)` — `try/except NotionTaskError`で保護されている
2. `record_completion(page_id, start_time, end_time, actual_mins, break_mins)` — **保護されていない**

(2)が非キュー対象の`NotionTaskError`(例: `validation_error`)を送出すると、`ack()`は
既に完了しているため例外はSlackから見て完全に無音のまま`on_complete`を素通りし、
`configure()`にBoltのグローバルエラーハンドラ(`@app.error`)も未登録のため、ユーザーへの
通知もカード再描画も`completed`への遷移も一切発生しない。一方でローカルのタイマーは
`_timer_complete`によりこの例外より**前に**`done`化されているため、「タイマーはdoneなの
にNotionのActual Mins/Break Minsは未記録、会話ステージも`active`のまま」という分岐した
不整合状態が残る。これがR-04(完了ボタンのサイレントno-op)の再現条件。

なお、以前の指示書が1-Bで指摘していた「`_guard_button`の戻り値を`if not ...`で判定して
いるため空文字列`""`で早期returnする」バグは、`tests/test_addendum34.py`の既存回帰テスト
(`test_guard_button_returns_empty_string_not_none_when_status_blank`等)が示す通り、
**現行コードでは既に`is None`判定に統一済みで解消されている**。したがって「Notion Status
が空」という単純なケース単体では、現在のコードは正しく可視エラーを返す
(`_validate_transition`が却下理由の文字列を返し、`_guard_button`が`chat_postEphemeral`
で通知する)。R-04として今回固定したのは、この既に修正済みの経路とは別の、
`record_completion`側の未保護例外という新しい欠陥である。

`response_url`(Slackの追加返信用URL、発行から30分・5回まで有効)は、コード全体を
grepしても一切参照されていないことを確認済み(`_button_context`/各`on_*`ハンドラは
すべてBot Token経由のWeb API — `client.chat_postMessage`/`chat_postEphemeral`/
`chat_update` — のみを使う)。したがってカード発行からの経過時間や`response_url`の
失効そのものは、この一連のバグの直接原因ではない。

---

## 2. タイマー状態(`STATE["timers"][page_id]["state"]`)

`pure._timer_start/_pause/_resume/_complete/_abandon`が状態遷移を行う。

```
None (未着手)
  └─ start_task ──────────────► running
running
  ├─ pause_task ──────────────► paused
  ├─ complete_task ───────────► done (終端)
  └─ 24時間放置GC ────────────► abandoned
paused
  ├─ resume_task ─────────────► running
  ├─ complete_task ───────────► done (終端)
  └─ 24時間放置GC ────────────► abandoned
abandoned
  └─ start_task ──────────────► running (C-2: 再着手を許可)
done
  └─ (終端。以降の遷移はすべて`_validate_transition`が拒否)
```

`ACTION_ALLOWED_TIMER_STATES`(pure.py:506)が許可される現在状態を定義する。
`complete_task`だけはタイマー状態を問わず許可される
(`ACTION_ALLOWED_TIMER_STATES`に含めない設計。異常系でNotion Statusさえ
`In Progress`ならタイマーが消えていても完了を許可するため)。

### デッドロック候補

なし。ただし「出る条件」欄の通り、`done`は意図的な終端であり、そこからの遷移は
`current_status == STATUS_DONE or timer_state == "done"`により`_validate_transition`
が常に拒否する(C-1)。

---

## 3. Notion Status

`pure.py`で定義される実DBの選択肢: `Ready` / `Clarifying` / `Inbox` / `In Progress` /
`Blocked` / `Deferred` / `Done`。

- `Inbox`・`Clarifying`はスキーマ上の選択肢として定義・`normalize_status`のエイリアス
  対象にはなっているが、agent.py側のどの書き込みパスからも実際にセットされることは
  ない(死んだ選択肢。`create_task`のデフォルトは`Ready`)。
- `ACTION_ALLOWED_CURRENT_STATUS`(pure.py:498)がボタンごとに許可される現在Statusを
  定義する:
  - `start_task`: `Ready` / `Blocked` / `Deferred` から許可(C-1: Blocked/Deferredからの
    復帰も着手として扱う)
  - `complete_task`: `In Progress`のみ
  - `pause_task`/`resume_task`/`consult_task`/`postpone_task`は`ACTION_ALLOWED_CURRENT_STATUS`
    に未登録 = Status不問(タイマー状態側の制約のみ適用)
- `Done`は`_validate_transition`内で最優先チェックされる恒久的終端(C-1)。

### WIP制限との関係(1件のみ同時進行)

`_find_wip_conflict`(agent.py:1109)は`STATE["timers"]`を走査し、`state`が
`running`/`paused`のエントリと衝突判定する。ただしNotion側が既に`Done`なのに
ローカルの`timers`が古いままの場合は`_find_wip_conflict`内でNotionを再取得して
ローカル側を補正する(R-7、`test_find_wip_conflict_corrects_stale_done_timer`で
カバー済み)。`要確認`/`Blocked`状態のWIP算入ルールはPhase 4で未定義(指示書付録参照)。

---

## 4. Phase 0 テスト実行結果

`python -m pytest`(環境変数なし・ネットワークなし)を実行し、以下を確認した:

- 既存テスト **108件** はすべてパス(実行前と変わらず。指示書記載の「105 tests」との
  差異はテストの本数を減らしていないことのみが受入基準のため問題視していない)
- `tests/test_regression_20260822.py`に追加したR-01〜R-06は**全6件が現状で失敗する**
  ことを確認済み
- 既存テストのうち、R-01〜R-06の期待値と矛盾するものは**なし**(全108件が新規テスト
  追加後も無変更でパスしているため)

## 5. 判断が必要な事項(申し送り、Phase 0時点)

- R-02「実績として受理される」の具体的な永続化方法(既存`record_completion`の流用か、
  新規メソッドか)はPhase 1で決定する。今回のテストはメソッド名に依存しない形
  (Notionクライアントへの何らかの呼び出し発生 + 引数に80が含まれること)で書いた。
- R-04の根本原因は特定できたが、`record_completion`をtry/exceptで保護する際、
  「Notion側はStatus=Done・タイマーはdone・ActualMins/BreakMinsは未記録」という
  半端な状態からのリトライ/復旧方針(pending_writesに積むのか、タイマー側をロール
  バックするのか)はPhase 1で設計判断が必要。

> 上記2点はいずれもPhase 1で解決した。詳細は以下「6. Phase 1実装後の変更点」を参照。

---

## 6. Phase 1 実装後の変更点

判断(ユーザー指示)に基づき、以下を実装した。会話ステージ表(1節)・完了処理の
非対称性(1節末尾)は**Phase 0時点の記録として意図的にそのまま残してある**
(何が壊れていたかの記録)。実装後の実際の挙動は以下を正とする。

### 6-1. 意図分類(1-A) — `pure.classify_intent`

`on_message`は、会話ステージを見る**前に** `classify_intent(text)` を評価する。
キーワードのみで判定し(LLM非依存、`INTENT_CANCEL_INPUT` > `INTENT_COMPLETE` >
`INTENT_REPORT_ACTUAL` > `INTENT_POSTPONE` > `INTENT_CONSULT` > `INTENT_PAUSE` >
`INTENT_STATUS` > `INTENT_OTHER`の優先順)、以下の3つだけを現在のステージより
優先して処理する(スコープを絞った意図的な選択。PAUSE/POSTPONE/CONSULT/STATUSの
テキストトリガーは今回実装していない — 分類はするが特別処理はせず、既存の
ステージベース処理にそのまま流れる):

- **`INTENT_CANCEL_INPUT`**(取消/キャンセル/やめる/中止): 現在のステージが
  `awaiting_*`(`_AWAITING_STAGES = {awaiting_start_time, awaiting_bottleneck,
  awaiting_postpone}`)なら`_cancel_awaiting_input`で即座に脱出する。既存の
  Notionページ(`page_id`/`existing_page_id`)があれば`active`へ戻し(ページを
  失わない)、無ければ`STATE[key]`ごと破棄する。
- **`INTENT_COMPLETE`**: `_page_id_for_intent_shortcut(state)`が解決できる
  (=`page_id`または`existing_page_id`がある)限り、ステージが`completed`
  以外ならどのステージからでも`_complete_task_flow`を直接呼ぶ(ボタン経由の
  `on_complete`と完全に同じ関数。完了経路は1本のみ)。
- **`INTENT_REPORT_ACTUAL`**: 同様にpage_idが解決でき、かつ`_extract_minutes(text)`
  で分数が抽出できた場合のみ処理する。直前のメッセージが`INTENT_COMPLETE`だった
  (`STATE[key]["last_intent"] == INTENT_COMPLETE`)場合は実績値を完了処理へ渡す
  (`_complete_task_flow(..., actual_mins_override=...)`)。そうでなければ
  `_record_actual_only`で実績のみ記録し、Statusには触れず完了確認を促す
  (判断1)。

`awaiting_start_time`自体にも変更がある:

- **タイムアウト(30分、`pure.AWAITING_INPUT_TIMEOUT_MINUTES`)**: `awaiting_*`へ
  入る全箇所(`handle_task_collection`/`handle_postpone_reply`/`on_consult`/
  `on_postpone`)が`expires_at`を設定する。`on_message`は意図分類より前に
  `_is_awaiting_expired`を確認し、期限切れなら`_cancel_awaiting_input`で解除する。
- **登録失敗時のクリア**: `handle_start_time_reply`内のNotion書き込み
  (`create_task`/`update_status`/`update_scheduled_start`)はいずれも
  try/exceptで包まれ、非キュー対象の`NotionTaskError`発生時は
  `_clear_awaiting_on_registration_failure`が明示的に失敗を通知したうえで
  `STATE[key]`を破棄する(旧実装では例外がここを素通りし、`awaiting_start_time`
  に無期限に残っていた)。
- **過去の開始時刻 = 「すでに着手済み」**: `_validate_start_datetime`
  (pure.py)から`start_dt <= now`の却下を削除し、締切超過のみを却下理由とした。
  `handle_start_time_reply`は`is_past_start = start_dt <= now`で分岐し、
  過去時刻なら(a) 未来スケジュールの衝突チェックの代わりにWIP制限
  (`_find_wip_conflict`)を確認、(b) 新規タスクは`create_task(..., status=
  STATUS_IN_PROGRESS)`で作成、既存ページは`update_status(...,
  STATUS_IN_PROGRESS)`、(c) いずれもローカルタイマーを`_timer_start(timer,
  start_dt)`で直ちに`running`化し、start_reminderは予約しない。
- **同一警告の連続表示への脱出案内**: `_post_warning_or_escape`が
  `STATE[key]["last_warning_text"]`/`["warning_repeat_count"]`で直近の警告文と
  比較し、2回連続で同じ文言を返そうとした場合は定型文の代わりに
  「取消/キャンセルで脱出できる」案内を追記する。

### 6-2. 全ハンドラの可視応答保証(1-B) — `_safe_button_handler`

`on_start`/`on_pause`/`on_resume`/`on_complete`/`on_consult`/`on_postpone`の
6つすべてに`@_safe_button_handler`デコレータを付与した。`ack()`後に送出された
未捕捉の例外を最終防波堤として捕まえ、`chat_postEphemeral`で
「⚠️ 処理中に内部エラーが発生しました」を必ず返す(個々のハンドラが既に
`NotionTaskError`等を握って可視応答済みの経路はそこでreturnするため、ここまで
例外は伝播しない)。

R-04の直接の原因だった「`on_complete`が2回に分けてNotionへ書き込み、2回目が
無保護だった」問題は、`NotionTaskClient.complete_task()`(Status=Done +
Start/End Time + Actual/Break Minsを1回の`pages.update`にまとめる新メソッド)
を新設し、`_complete_task_flow`から1回の書き込みだけで完結させることで構造的に
解消した(判断2)。書き込みが失敗/キュー投入された場合、ローカルの
タイマー・会話ステージは一切変更しない(`_timer_complete`の呼び出しは書き込み
成功後のみ)。そのため失敗時にNotion側へ書き込まれるものは無く、もう一度
「完了」を実行するだけで安全に再試行できる(ロールバック処理は作っていない
— 判断2の指示通り)。

### 6-3. 状態取得の単一化とボタン名の動的化(1-C)

**単一の状態取得関数**: `_current_effective_state(page_id)`
(agent.py)を新設した。Notionを都度re-fetchし、取得できたStatusでローカルの
`timers`状態を補正した`(task_snapshot, timer_state, timer_entry,
notion_status)`を返す。**`_rerender_card`(カード描画)と
`_process_reminder_entry`(リマインダ抑止判定)はいずれもこの関数だけを経由する**
(`tests/test_phase1.py::test_card_render_and_reminder_share_single_state_getter`
でソースを検証)。取得自体が失敗した場合は全てNoneを返す(R-5: fail-safe)。

`_process_reminder_entry`は、Notion取得が失敗した場合にfail-open(未着手と
決めつけて誤通知)していたのをやめ、`_REMINDER_STATUS_RETRY_MINUTES`(5分)だけ
`run_at`を遅らせて送信自体を保留する(R-05)。

**ボタン名の直書き排除**: `_button_label_hint(timer_state, action_id)`が
`_card_action_elements`の実際の描画結果からラベル文字列を引く。
`_process_reminder_entry`(start_reminder/chase15)と`_gc_long_running_timers`の
案内文はこれを使うよう置き換えた。特に`_gc_long_running_timers`は
**abandoned化した直後に`_rerender_card`を呼んでいなかった**ため、案内文が
「▶ 着手」を指しても実際のカードには古いボタン(☕休憩/✅完了等)が残る
バグがあった(付録の観測4と同型)。abandon直後の再描画呼び出しを追加して
修正した。

### 6-4. 経過時間の表示・naive datetime(1-D)

`pure._format_elapsed_minutes(total_minutes)`を新設し、60分未満は「M分」、
60分以上は「H時間M分」で表示するよう`_timer_status_line`を変更した
(日跨ぎ・24時間超でも単純に時間を積み上げるだけでよいことを
`test_elapsed_time_over_24_hours_formats_as_hours_and_minutes`で確認)。

naive datetimeは`agent._load_state`内の破損ファイル名生成の1箇所のみ残って
いた(タイムゾーン付き日時同士の比較・減算には使われておらず実害はなかったが)
JST付きに統一した。`tests/test_phase1.py::test_no_naive_datetime_now_calls_remain`
がast解析で引数無しの`datetime.now()`呼び出しの再発を検知する
(docstring中の地の文言及は誤検出しない)。

### 6-5. 会話ステージへの追加フィールド

`STATE[key]`に以下のフィールドが追加された(既存の`stage`/`page_id`/
`pending_task`等に加えて):

| フィールド | 意味 |
|---|---|
| `expires_at` | `awaiting_*`のタイムアウト期限(ISO8601)。`_awaiting_expires_at()`で設定 |
| `last_intent` | 直前に処理したメッセージの`classify_intent`結果。REPORT_ACTUALがCOMPLETEの続きかどうかの判定に使う |
| `last_warning_text` / `warning_repeat_count` | 同一警告の連続表示を検知するためのトラッキング |

---

## 7. Phase 2 着手時の追加判断(状態機械・意図分類・書き込み順序は不変)

Phase 2着手にあたりユーザーから3点の追加判断があった。**いずれもPhase 1で確定した
状態遷移・`classify_intent`の優先順位・Notion書き込み順序ロジックには手を入れておらず、
表示文言またはNotion書き込み内容(新規プロパティの追加書き込み)のみの変更である。**

### 7-1. 未実装意図(PAUSE/POSTPONE/CONSULT/STATUS)への案内(判断1)

Phase 1では「スコープを絞ってCOMPLETE/REPORT_ACTUAL/CANCEL_INPUTのみ特別処理する」
という判断をしたが、副作用として`active`ステージで2通目以降のテキストが完全に
無反応(👀のみ)になっていた。`_guidance_for_unhandled_intent`を新設し、`active`
ステージに限り、これら4意図をタイムアウト無しで案内する:

- PAUSE/POSTPONE/CONSULT: `_button_label_hint`(1-Cで導入済み)で実際に描画中の
  ボタンラベルを名指しする。ボタンが今の状態では押せない(例: 未着手なのに休憩)
  場合はボタン名を出さず、状態が合っていない旨のみ案内する。
- STATUS: `_current_effective_state`(1-Cの単一状態取得関数)経由で現在の状態を
  1行要約して返す。

`awaiting_bottleneck`/`awaiting_postpone`等、自由記述をそのままLLMに渡す
ステージでは意図分類による横取りを行わない(誤検知でユーザーの入力を握り潰さない
ため。`test_unhandled_intent_guidance_does_not_fire_outside_active_stage`で
「休憩」という単語を含むボトルネック報告が正しく処理されることを確認)。

### 7-2. Break Mins の「0固定」廃止(判断2前段)

`_record_actual_only`および`_complete_task_flow`の`actual_mins_override`経路
(直前に完了意図があったスレッドでの実績報告合流)は、休憩時間の実測データを
持たない。これまで`break_mins=0`を書き込んでいたが、「0分=休憩しなかった」という
誤った断定になるため、`None`(未入力)に変更した。`NotionTaskClient.record_completion`
/`complete_task`は`break_mins=None`の場合、Break Minsプロパティ自体を書き込みから
除外する(既存のBlock Kit表示側も`_format_accuracy_report`が`None`を「休憩: 不明」
と表示するよう対応済み)。実タイマー計測による完了(`measured`分岐)は、実測値が
真に0分であっても意味のある実測値なので、これまで通り0を書き込む。

### 7-3. Actual Source(timer / self_report)プロパティの追加(判断2、承認済み)

**Notionスキーマ変更(要ユーザー承認、承認取得済み)**: `Actual Source`
(Select型、選択肢`timer`/`self_report`)を追加した。`Actual Mins`の出所を区別し、
将来の見積補正ロジックがタイマー実測と自己申告を混同しないようにするための
プロパティ。

- 書き込み契機は「`actual_mins`を伴う完了/実績記録が実際に発生したとき」のみ。
  Statusのみを書く(計測データが無い)完了では一切書き込まない
  (`test_notion_complete_task_without_actual_mins_never_writes_actual_source`)。
- `_complete_task_flow`の実タイマー計測分岐 → `ACTUAL_SOURCE_TIMER`。
- `_complete_task_flow`の`actual_mins_override`分岐(タイマーが動いていても、
  ユーザーがテキストで分数を上書き申告した時点でその数値は自己申告であり実測
  ではない、という判断)→ `ACTUAL_SOURCE_SELF_REPORT`。
- `_record_actual_only`(単独の実績報告) → `ACTUAL_SOURCE_SELF_REPORT`。
- **既存行は空のまま**: `actual_source=None`のときはプロパティ自体を書き込みから
  除外する(既存の完了済みタスクへ一括で`timer`を埋め戻すことは意図的にしない。
  出所不明なものは空であることが正確な記録という判断による)。
- Notion側の実DBにこのプロパティ・選択肢がまだ無い場合、`_filter_known_properties`
  が黙ってスキップするため書き込みエラーにはならない(後方互換)。ただし
  `NotionTaskClient.validate_schema()`の起動時チェックに`PROP_ACTUAL_SOURCE`を
  必須プロパティとして追加し、選択肢`timer`/`self_report`の存在も検証するように
  した(未作成の場合は警告ログのみ、非致命的)。
- 実際のNotion DBへのプロパティ追加はNotion側の仕様上API経由では選択肢を事前定義
  できないため、`README.md`の指示通りUIから手動作成する必要がある(このコード
  変更だけでは自動的には反映されない)。
- 将来3つ目の選択肢(例: `estimated`)を追加する際は、Notionのスキーマ更新APIが
  選択肢リストを丸ごと置き換える仕様のため、既存の`timer`/`self_report`を必ず
  含めて指定すること(README.md/notion_task_client.pyのコメントに明記済み)。

---

## 8. Phase 2: 表示層の統一

対象はLLM自由文(`pm_response`/`advice.content`)がSlackへ渡る経路のみ。
**状態機械・意図分類の優先順位・Notion書き込み順序(Phase 1で確定済み)には
一切手を入れていない。**

### 8-1. レンダリング層 — `_render_llm_text` / `_post_llm_text`

`pure.to_slack_mrkdwn` / `pure.correct_count_phrase` / `pure.split_body_and_detail`
の3つの純関数を、`agent._render_llm_text`が1箇所で束ねる。LLM自由文をSlackへ送る
呼び出しは(ボタンハンドラの内部通知等を除き)すべて`agent._post_llm_text`経由に
統一した(`decomposition.pm_response`/`result.pm_response`/`judgement.pm_response`/
`advice.content`のいずれも直接`client.chat_postMessage`へは渡していない。
`test_no_llm_free_text_posted_via_raw_chat_post_message`でソース上固定)。

- **Markdown→mrkdwn変換**(項目1/3): `**太字**`→`*太字*`、`# 見出し`→`*見出し*`、
  Markdownテーブルは箇条書きへ変換する(Slackの`mrkdwn`はGitHub風Markdownと
  非互換なため、生のまま送ると`**`やパイプ文字がそのまま表示されてしまう —
  実機ログの観測6)。
- **件数の機械補正**(項目5): 本文中の「以下N点」を、実際のリスト長
  (`missing_or_vague_fields`/`subtasks`)に置き換える。LLMの主張する件数は信用
  しない(実機ログの観測8)。
- **本文3行制限**(項目6): 3行を超える分は`context`ブロックへ退避する。

### 8-2. 重複プロンプトの解消(項目4) — 方針A、コード側で解消

最初の実装では`TaskExtraction.pm_response`のフィールド説明に「次のステップには
触れるな」という指示を追記する方式を取ったが、**LLMは実際にコードが表示する
固定文の文面を知らない(プロンプトにも渡していない)ため、この方式では重複を
「守りようがない」**というレビュー指摘を受け、方針を変更した(以下「方針A」)。

方針A: **「定型フェーズ」ではresult.pm_response(LLM自由文)をSlackへ一切表示せず、
固定文のみを表示する。** LLM側の協力や遵守に一切依存しない、コード側で構造的に
重複を防ぐ方式。該当する定型フェーズは以下の5箇所(いずれも`handle_task_collection`
/`handle_start_time_reply`内の「タスクが正常に確定・登録された」通知であり、
タスク内容への指摘を伴わない):

| # | 関数 | フェーズ |
|---|---|---|
| 1 | `handle_task_collection` | 5項目確定 → 開始時刻確認を促す |
| 2 | `handle_start_time_reply` | 既存ページ・過去時刻(すでに着手済みとして受理) |
| 3 | `handle_start_time_reply` | 既存ページ・未来時刻(スケジュール確定) |
| 4 | `handle_start_time_reply` | 新規タスク・過去時刻(登録+着手済み) |
| 5 | `handle_start_time_reply` | 新規タスク・未来時刻(登録+スケジュール) |

逆に、LLM自由文を**引き続き表示する**のは「タスク内容・入力内容への指摘が必要な
場面」に限定される: 5項目未確定時の不足指摘(`missing_or_vague_fields`を伴う)、
開始時刻が確定できない場合の聞き返し、ボトルネック報告への助言、延期理由の
正当性判断、分解モードでの説明。これらはタスク固有の内容を理解した応答が必要で
あり、固定文に置き換えることはできない。

`tests/test_phase2_display.py`の5テスト(`test_task_collection_ready_transition_
excludes_llm_free_text`等)が、各定型フェーズで`result.pm_response`に仕込んだ
一意のマーカー文字列がSlackへの投稿(text/blocks いずれにも)一切現れないことを
機能テストとして固定している(プロンプト指示の有無に関係なく、コードが構造的に
除外することを検証する)。

### 8-3. 固定文言の表記ルール

**Bot出力の固定文言はSlack mrkdwn(`*太字*`など単一アスタリスク)で書く。
GitHub風Markdown(`**太字**`、見出し`#`、テーブル`| a | b |`)は書かない。**
Slackの`mrkdwn`はGitHub Markdownと非互換であり(`**太字**`はそのまま`**`付きで
表示され、テーブル記法は一切解釈されない)、固定文言は最初から正しい記法で
書けば変換ヘルパを経由する必要が無い。このルールは
`tests/test_phase2_display.py::test_no_hardcoded_double_asterisk_bold_in_source`
/`test_no_hardcoded_markdown_table_syntax_in_source`がソース走査(ast経由で
文字列リテラルのみを対象にする。`**kwargs`等のPython構文は対象外)で継続的に
検証する。

### 8-4. 「全Bot出力がBlock Kit経由」の適用範囲(判断: 43箇所は対象外)

claude_code_prompt.mdの受入基準「全Bot出力がBlock Kit経由であることを確認する
テストがある」について、ユーザーの判断により以下を正式な設計とする:

> **LLM自由文は`_post_llm_text`経由でBlock Kit化に統一し、固定文言はSlack
> mrkdwnで直接記述する(chat_postMessageの`text=`に直接渡してよい)。**
> 固定文言をBlock Kit化しないのは「未対応」ではなく、意図的な**対象外**である。

理由:

- 実際に観測された「生のMarkdown表示」バグ(実機ログの観測6)は、LLM自由文
  にのみ発生しうる。固定文言は8-3のルールに従って書く限り、Markdown解釈違いの
  リスクが構造的に存在しない。
- 残り約43箇所(リマインダ/GCアラート/エラー通知等の固定文言)を機械的に
  Block Kit化することは、得られる実利(表示崩れの防止)に対して不釣り合いな
  変更量になる。
- 固定文言に`**太字**`やMarkdownテーブル区切り(`|---|`)が紛れ込んでいないこと
  は8-3のテストで継続的に保証される(=固定文言側にはそもそも今回のバグの
  発生条件が無い)。

したがって「全Bot出力がBlock Kit経由」は「**LLM自由文はすべて`_post_llm_text`
経由でBlock Kit化されている**」の意味で満たされている、と読み替える。43箇所の
機械変換は実施しない。

---

## 9. Phase 3: 入力体験の改善

目的は実機で観測された「登録完了まで 14:28→14:34 の6分」(観測11、30分タスクの20%)
を潰すこと。状態機械の骨格(Phase 1)・表示層の設計(Phase 2)は維持したまま、
**登録までの往復回数**を削る。

### 9-1. 優先度別の必須項目(項目3)

| 優先度 | 必須項目 |
|---|---|
| P0 | タスク名・締切・見積・5分着手アクション・稼働開始 |
| P1 | タスク名・締切・見積・稼働開始 |
| P2 | タスク名・締切・見積 |

(優先度自体はどの区分でも必須 — どの行が適用されるかを決めるため。)

設計上の判断:

- **見積もりは優先度によらず必須**。見積もりを出す行為自体がタスクを具体化させる
  効果を持ち、また空のままだとNotionの`Time Ratio`(= Working Time / Estimated Mins)
  が計算できず、将来の見積補正で使えない行になるため。
- 実機で過剰だったのは**「5分着手アクション」への詰め**であり、そこをP0限定に
  することで解決する。
- **稼働開始はP0/P1のみ必須**。P2(余力があれば)は着手予定を立てずに登録できる —
  これがP2の登録摩擦をいちばん下げる。この場合`Scheduled Start`/`Time Block`は
  書き込まず、開始リマインドも予約しない。

実装は`pure.required_fields_for_priority`(scheduled_start含む)、
`pure.required_extraction_fields_for_priority`(TaskExtractionのバリデータ用、
scheduled_startを除く)、`pure.requires_scheduled_start`の3つ。
`NotionTaskClient.create_task`は`estimated_mins=None`でも例外にしない**防御的**
許容を残しているが(通常フローでは到達しない)、到達した場合は警告ログを残す。

### 9-2. `/task` スラッシュコマンド + モーダル(項目1/5)

`/task`(引数はタスク名の初期値)でモーダルを開き、**1回の送信で登録まで完了**する。

- 検証は`pure.validate_task_modal_fields`が優先度別の必須項目に照らして行い、
  不足はブロック単位のエラー(`ack(response_action="errors", ...)`)として同じ
  モーダル内に返す。Slackの`optional`フラグは優先度に応じて動的に変えられない
  ため、**サーバー側の検証を正**とする。
- 稼働開始は`datepicker` + `timepicker`で受け取り、**テキストの日時パースを一切
  経由しない**。これにより「今日(YYYY-MM-DD)何時から着手しますか?」の決め打ちで
  日跨ぎを指定できなかった問題(観測12)が構造的に解消される(項目5)。
- 登録処理そのものはテキスト経路と同じ`_register_new_task`を呼ぶ
  (**登録経路を2本に分けない**)。テキスト経路と同じスレッド構造にするため、
  ルートとなるアンカーメッセージを先に投稿してそのtsをthread_tsに使う。

Slackアプリ側の設定(`commands`スコープ、Slash Commandsでの`/task`登録、
Interactivity有効化)が必要 — README.md参照。

### 9-3. 推定 + 承認(項目2/6)

「尋問」(不足項目を列挙して却下 → 再提出 → また却下)を「推定 + 承認」に置き換える。

- `TaskExtraction`に`scheduled_start`と`inferred_fields`({項目名: 推定根拠})を追加。
  LLMは投稿内容から一意に導出できる項目を推定で埋め、**必ず推定根拠を併記**する。
- 推定を含む場合は即登録せず`awaiting_approval`ステージへ入り、
  `build_approval_blocks`が推定根拠付きの承認カードを提示する
  (`[この内容で登録]` / `[修正する]`)。**推定値を無言で確定しない。**
- `[この内容で登録]`(`on_approve_task`)はボタン1回で登録まで完了する。
- `[修正する]`(`on_modify_task`)は確定済み+推定済みの値を初期値としてモーダルを
  開く(`private_metadata`に元スレッドの文脈を持たせ、送信時に新しいスレッドを
  作らず元スレッドへ戻す)。
- 項目6(解釈変更の明示)はこの仕組みに統合した: 「22の19時にリマインドして」を
  稼働開始時刻として解釈した場合も`inferred_fields`に根拠として記録され、
  承認カード上で明示される。無言で解釈を変える経路が存在しない。

推定が無く稼働開始も判明している場合は承認を挟まずそのまま登録する(往復ゼロ)。

### 9-4. 会話ステージの追加: `awaiting_approval`

| ステージ | 入る条件 | 出る条件 |
|---|---|---|
| `awaiting_approval` | `handle_task_collection`で必須項目が揃い、かつ`inferred_fields`が非空 | `[この内容で登録]`で`active`(または`awaiting_start_time`)へ / `[修正する]`→モーダル送信で`active`へ / 「取消」・30分タイムアウトで解除 / テキスト投稿は`handle_task_collection`で再解析され新しい提案になる |

`_AWAITING_STAGES`に含めたため、Phase 1-Aの取消・タイムアウトがそのまま効く。

必須項目確定後の分岐は`_proceed_after_task_confirmed`に集約した:

1. 稼働開始が判明 → 妥当性・衝突を確認して`_register_new_task`(登録完了)
2. 稼働開始が未確定でP2 → 稼働開始なしで`_register_new_task`(登録完了)
3. 稼働開始が未確定でP0/P1 → 従来通り`awaiting_start_time`へ

1で妥当性・衝突に引っかかった場合は黙って別の時刻に丸めず、理由を提示したうえで
3(確定フェーズ)へ落とす。

### 9-5. 完了報告のモーダル化(項目4)

- **タイマー計測データがある場合はモーダルを挟まず即完了**する(往復を増やさない
  というPhase 3の目的に沿う)。`Actual Source`は`timer`。
- 計測データが無い場合のみ完了報告モーダルを開く。従来はここで
  「⚠️ 計測データが見つからないため実績時間は記録されません」と実績を取り逃して
  いた。`Actual Source`は`self_report`。
- モーダルが開けなかった場合(trigger_id失効等)は完了そのものは記録する
  フォールバックを持つ(無音のno-opにしない — Phase 1-Bの原則)。
- 休憩時間は任意入力。**未入力=不明(None、プロパティを書き込まない)、明示的な0=
  「休憩しなかった」という有意な申告**として区別する(Phase 2判断2の継続)。
- テキスト経路(Phase 1のCOMPLETE/REPORT_ACTUAL意図)はfallbackとして維持する。

**判断**: 指示書は2つ目の入力欄として「中断回数」を挙げているが、Notionスキーマに
中断回数を保存する先が無い(あるのは`Break Mins` = 休憩"分")。スキーマは変更しない
制約があるため、2つ目の入力は**「休憩時間(分)」**とした。中断回数を記録したい場合は
Notionスキーマへの`Break Count`(Number)追加が別途必要になる。
