"""Phase 0: 2026-08-19〜08-22 の #inbox 実機ログで観測された未解決バグの回帰テスト(R-01〜R-06)。

これらのテストは Phase 1 の実装前提として「現状は失敗する」ことを固定するために追加した。
Phase 1 の該当項目を実装したら、このファイルのテストがすべてパスすることを確認すること。
期待値は claude_code_prompt.md の Phase 0 節にある表と、実機ログ(付録)に基づく。

R-04 について: 指示書の1-Bが挙げていた `_guard_button` の falsy 判定バグ(`if not
_guard_button(...)`)は、tests/test_addendum34.py の回帰テストが示す通りすでに修正済み
だった。しかし「完了ボタン押下→サイレントno-op」という実機症状そのものは再現できた。
原因は `_guard_button` ではなく `on_complete` 内の2回目のNotion書き込み
(`record_completion`)が1回目(`update_status`)と違いtry/exceptで保護されておらず、
非キュー対象のNotionTaskError(validation_error等)が発生すると `ack()` 済みのハンドラ
内で無防備に例外送出し、`configure()`にはBoltのグローバルエラーハンドラ(`@app.error`)も
未登録のため、ユーザーには一切通知されずローカルのタイマーだけ`done`化して処理が
消える。response_url(30分で失効するSlackの追加返信用URL)はコード内のどこからも
参照されておらず、この経路には一切関与していないことをgrepで確認済み(参照:
`_button_context`/`on_complete`はすべて`client.chat_postMessage`等のWeb API呼び出しの
みを使い、`body["response_url"]`や`respond()`は未使用)。
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import agent
import notion_task_client as ntc
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _base_pending_task():
    return {
        "task_name": "テストタスク",
        "due_date": "2026-08-25",
        "priority": pure.PRIORITY_P1,
        "estimated_mins": 30,
        "micro_action": "着手アクション",
        "pm_feedback": "",
    }


def _setup_awaiting_start_time_after_registration(mocker, channel, thread_ts, page_id):
    """R-01/R-02/R-03共通のセットアップ。延期承認後の再宣言等、Notion登録は既に完了して
    いる(page_idが存在する)が、稼働開始時刻の再確認待ち(awaiting_start_time)に戻っている
    状態を再現する。実機ログの15:58〜15:59のやり取りはこの状態で発生していた。"""
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "existing_page_id": page_id,
        "pending_task": _base_pending_task(),
        "updated_at": agent._iso_now(),
    }
    client = mocker.MagicMock()
    client.auth_test.return_value = {"user_id": "UBOT"}
    client.conversations_replies.return_value = {"messages": [], "has_more": False}
    return client, key


def _post(client, channel, thread_ts, ts, user, text):
    event = {
        "client_msg_id": f"ev-{ts}",
        "channel": channel,
        "ts": ts,
        "thread_ts": thread_ts,
        "user": user,
        "text": text,
    }
    agent.on_message(event, client)


# ---------------------------------------------------------------------------
# R-01: Notion 登録完了後に「完了」を投稿 → 完了処理が走る。開始時刻の再入力を要求しない。
# ---------------------------------------------------------------------------

def test_r01_complete_after_registration_is_not_swallowed_by_start_time_reask(mocker):
    """実機ログ15:58: ユーザーが「完了」と投稿しても、状態がawaiting_start_timeのままだと
    intentを見ずにhandle_start_time_replyへ渡り、StartTimeExtractionが過去日時を返した
    瞬間に`_validate_start_datetime`で機械的に却下される(=デッドロック)。
    Phase 1-A実装後は、完了の意図を状態より先に処理し、完了として扱われるべき。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "1000.001", "page-r01"
    client, key = _setup_awaiting_start_time_after_registration(mocker, channel, thread_ts, page_id)

    # 実機ログと同様、LLMが「完了」から過去日時をStartTimeとして誤抽出したケースを再現する。
    past_result = agent.StartTimeExtraction(
        is_confirmed=True,
        start_datetime="2020-01-01T09:00:00+09:00",
        pm_response="",
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=past_result)

    _post(client, channel, thread_ts, "1000.002", "U1", "完了")

    agent.notion.update_status.assert_any_call(page_id, agent.STATUS_DONE)
    assert agent.STATE[key]["stage"] != "awaiting_start_time"


# ---------------------------------------------------------------------------
# R-02: Notion 登録完了後に「実作業時間80分」を投稿 → 実績として受理される。
# ---------------------------------------------------------------------------

def test_r02_report_actual_minutes_after_registration_is_accepted(mocker):
    """実機ログ15:58〜15:59: 「実作業時間1時間20分」等の実績報告も、完了報告と同様に
    handle_start_time_replyに飲み込まれ、過去日時却下の警告を繰り返し返すだけだった。
    実績時間の申告はNotionへ記録として受理されるべきで、開始時刻確認の警告を返すべきではない。

    Phase 1でどのNotionクライアントメソッドを使うか(record_completion流用か新設か)は
    未確定のため、特定メソッド名には依存しない。以下の3点のみを検証する:
      ① 完了/実績受理の経路に入り、Notionへの書き込みが最低1回発生すること
      ② その書き込みの引数のどこかに実作業時間80(分)が渡っていること
      ③ awaiting_start_time から抜けていること(開始時刻の再確認ループに留まらない)
    """
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "1001.001", "page-r02"
    client, key = _setup_awaiting_start_time_after_registration(mocker, channel, thread_ts, page_id)

    past_result = agent.StartTimeExtraction(
        is_confirmed=True,
        start_datetime="2020-01-01T09:00:00+09:00",
        pm_response="",
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=past_result)

    _post(client, channel, thread_ts, "1001.002", "U1", "実作業時間80分")

    # ① 何らかのNotion書き込みが発生していること(完了/実績受理の経路に入ったこと)
    assert agent.notion.mock_calls, (
        "実作業時間の申告がNotionへの書き込みを一切発生させていない"
        "(=完了/実績受理の経路に入っていない)"
    )

    # ② 呼び出し引数のどこかに80(分)が渡っていること(メソッド名は問わない)
    def _call_contains_80(call) -> bool:
        values = list(call.args) + list(call.kwargs.values())
        return any(v == 80 for v in values if isinstance(v, int) and not isinstance(v, bool))

    assert any(_call_contains_80(call) for call in agent.notion.mock_calls), (
        "実作業時間(80分)がNotionへの書き込み引数として渡されていない: "
        f"{agent.notion.mock_calls!r}"
    )

    # ③ awaiting_start_time から抜けていること
    assert agent.STATE.get(key, {}).get("stage") != "awaiting_start_time", (
        "実績報告後もawaiting_start_timeに留まったまま(開始時刻の再確認ループを抜けていない)"
    )


# ---------------------------------------------------------------------------
# R-03: 同一の警告メッセージが3回連続で返る入力列 → 3回目までに脱出手段が提示される。
# ---------------------------------------------------------------------------

def test_r03_repeated_identical_warning_offers_escape_by_third_reply(mocker):
    """Phase 1実装後の再設計についての注記: 実機ログの3入力(「完了」「実作業時間1時間20分」
    「14:30から作業して15:50に終わりました」)は、Phase 1-Aの意図分類により1メッセージ目
    (「完了」)の時点で即座に完了処理へ短絡されるようになった(R-01で検証済み)。つまり
    元のログの入力列はもはやこのデッドロックを再現しない — それ自体がPhase 1の目的通りの
    直った結果である。

    そのためR-03は、意図分類のどのキーワードにも該当しない(INTENT_OTHERのまま
    awaiting_start_timeに留まり続ける)真に曖昧な入力列で、「同一警告2回連続 → 3回目を
    待たずに脱出手段を提示する」という別レイヤーの安全網(1-A項目5)を検証する内容に
    差し替えた。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "1002.001", "page-r03"
    client, key = _setup_awaiting_start_time_after_registration(mocker, channel, thread_ts, page_id)

    ambiguous_result = agent.StartTimeExtraction(
        is_confirmed=False,
        start_datetime=None,
        pm_response="⚠️ 開始時刻が確定できません。具体的な時刻を教えてください。",
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=ambiguous_result)

    user_inputs = ["あとで", "そのうち", "後で連絡します"]
    for i, text in enumerate(user_inputs):
        assert agent.classify_intent(text) == "OTHER", f"{text!r} が意図分類で短絡されてしまい前提が崩れている"
        _post(client, channel, thread_ts, f"1002.{i:03d}", "U1", text)

    last_text = client.chat_postMessage.call_args_list[-1].kwargs.get("text", "")
    assert "取消" in last_text or "キャンセル" in last_text, (
        f"3回目の応答に脱出手段の案内が含まれていない: {last_text!r}"
    )


# ---------------------------------------------------------------------------
# R-04: 完了ボタン押下(スレッド内、カード発行から30分超経過後)→ 何らかの可視レスポンスが
# 返る(無音でない)。
#
# 再調査の結論:
#   - response_url(30分で失効するSlackの追加返信URL)はコード内で一切使われていない
#     (grep済み)。ハンドラは常にBot Token経由のWeb API(chat_postMessage等)のみを使う
#     ため、カード発行からの経過時間・response_urlの失効は直接の原因ではない。
#   - 「Notion Status が空」の単純なケースは _guard_button が可視エラーを返すため
#     既に解消済み(_guard_button自体のfalsy判定バグもtest_addendum34.pyの回帰テストが
#     示す通り修正済み)。
#   - 実際に再現できたのは on_complete 内の**2回目**のNotion書き込み
#     (`record_completion`)。1回目の`update_status`はtry/except NotionTaskErrorで
#     保護されているが、`record_completion`はそのままraiseされる。非キュー対象の
#     NotionTaskError(例: validation_error)がここで発生すると、`ack()`は既に完了して
#     いるためSlack側はスピナーが消えるだけで、以降のchat_postMessage/カード再描画/
#     `STATE`の`completed`遷移が一切実行されず、ユーザーには完全に無反応となる。
#     configure()にBoltのグローバルエラーハンドラ(`@app.error`)も登録されていないため、
#     この例外はログに残るのみでSlack側には何も通知されない。
#     ローカルのタイマーは`_timer_complete`により`done`化された後にこの例外が起きるため、
#     「タイマーはdoneなのにNotionのActual Mins/Break Minsは未記録、会話stageもactiveの
#     まま」という不整合状態が残る(スレッド内での押下・カードの経過時間そのものは
#     この再現に必須ではなく、record_completionが非キュー対象エラーを返すことが本質)。
# ---------------------------------------------------------------------------

def test_r04_complete_button_silently_swallows_unguarded_record_completion_error(mocker):
    channel, thread_ts, page_id = "C1", "1.1", "page-r04"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": agent._iso_now()}
    # 前日11:23着手・翌0:50押下相当(カード発行から30分を大きく超えた経過)を再現する。
    started_at = datetime(2026, 8, 21, 11, 23, tzinfo=TZ)
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running",
        "owner_user_id": "U1",
        "channel": channel,
        "thread_ts": thread_ts,
        "message_ts": thread_ts,
        "task_name": "テストタスク",
        "current_start": started_at.isoformat(),
        "segments": [],
    }
    mocker.patch.object(
        agent.notion,
        "get_task",
        return_value={"status": agent.STATUS_IN_PROGRESS, "estimated_mins": "30", "slack_user": "U1"},
    )
    mocker.patch.object(agent.notion, "update_status", return_value=None)
    mocker.patch.object(
        agent.notion,
        "record_completion",
        side_effect=ntc.NotionTaskError("プロパティ検証エラー", code="validation_error"),
    )

    client = mocker.MagicMock()
    body = {
        # 実機同様、スレッド内(thread_ts付き)のメッセージに付いたカードでの押下を再現する。
        "actions": [{"value": page_id}],
        "channel": {"id": channel},
        "message": {"ts": thread_ts, "thread_ts": thread_ts},
        "user": {"id": "U1"},
    }
    ack = mocker.MagicMock()

    try:
        agent.on_complete(ack, body, client)
    except ntc.NotionTaskError:
        pass  # 現状は捕捉されず素通りする(これ自体がバグ)。テストの主張は下のassertで行う。

    assert client.chat_postMessage.called or client.chat_postEphemeral.called, (
        "record_completionの非キュー対象エラーが未捕捉のまま伝播し、"
        "完了ボタン押下がユーザーに一切見える形で応答していない(サイレントno-op)"
    )


# ---------------------------------------------------------------------------
# R-05: 状態「作業中」のタスクに未着手リマインダのジョブが発火 → 送信が抑止される。
#
# 動作確認の結果: get_task が正常応答するケースは既に抑止されていた(既に解消済み)。
# ただし get_task が例外(一時的なNotion障害等)を送出した場合、statusがNoneにフォール
# バックし already_started=False となって「未着手」リマインダが誤送信される
# fail-open のバグが残っていることを確認した。実機の「作業中なのに未着手と言われた」
# 症状と一致するため、このケースをR-05として固定する。
# ---------------------------------------------------------------------------

def test_r05_start_reminder_suppressed_even_when_status_fetch_fails(mocker):
    page_id = "page-r05"
    mocker.patch.object(agent.notion, "get_task", side_effect=ntc.NotionTaskError("一時的なNotion障害"))
    client = mocker.MagicMock()
    now = datetime(2026, 8, 22, 0, 50, tzinfo=TZ)
    entry = {
        "kind": "start_reminder",
        "page_id": page_id,
        "channel": "C1",
        "thread_ts": "1.1",
        "task_name": "作業中のはずのタスク",
        "micro_action": "x",
        "run_at": now.isoformat(),
    }

    agent._process_reminder_entry(client, f"reminder:{page_id}", entry, now)

    assert not client.chat_postMessage.called, (
        "Notionステータス取得が失敗した際に、未着手リマインダを誤送信している"
        "(fail-openになっている)"
    )


# ---------------------------------------------------------------------------
# R-06: 前日11:23開始のタスクを翌日00:50に描画 → 経過時間が13時間27分相当になる。
# ---------------------------------------------------------------------------

def test_r06_elapsed_time_across_midnight_shown_as_hours_and_minutes(mocker):
    """経過秒数自体の計算(_timer_elapsed_seconds)は807分(=13時間27分)を正しく返すことを
    確認済み。しかし_timer_status_lineは常に生の分数(『経過807分』)で表示しており、
    13時間27分相当であることが一見してわからない。日跨ぎ・長時間経過時は時:分形式で
    表示するべき。"""
    start = datetime(2026, 8, 21, 11, 23, tzinfo=TZ)
    now = datetime(2026, 8, 22, 0, 50, tzinfo=TZ)
    entry = {"state": "running", "current_start": start.isoformat(), "segments": []}

    elapsed_seconds = pure._timer_elapsed_seconds(entry, now)
    assert round(elapsed_seconds / 60) == 807  # 13時間27分 ちょうど

    status_line = agent._timer_status_line("running", entry, now)
    assert "13時間27分" in status_line, (
        f"日跨ぎで13時間超経過しても分数のみの表示になっている: {status_line!r}"
    )
