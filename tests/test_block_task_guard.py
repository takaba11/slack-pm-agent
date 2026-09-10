"""G-8: 放置GCが、完了直後のタスクの Notion Status を Blocked で上書きする。

`block_task` は現ステータスが既に `Blocked` の場合しかスキップせず、`Done` を
除外していない。`_gc_long_running_timers` はスナップショットを取ってからロック外で
`block_task` を呼ぶため:

  24時間超のrunningタイマーをGCがスナップショット
  → 直後にユーザーが[完了]を押して Status=Done + 実績が書かれる
  → GCの block_task が Done を見て「Blockedではない」と判断し Status=Blocked を上書き
  → #alerts に「Blockedに変更しました」と投稿

後段のロック内ガードは(既にdoneなので)タイマーを触らないため、NotionのBlockedを
戻す処理はどこにも無い。実績付きの完了済みタスクがBlockedのまま毎日の巡回に
現れ続ける。

設計原則(Doneは恒久的な終端 — `_validate_transition` の先頭ガード)にも反する。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent
import pure
import scheduler as standup_scheduler

TZ = ZoneInfo("Asia/Tokyo")


def test_block_task_never_overwrites_done(mocker):
    notion = mocker.MagicMock()
    notion.get_task.return_value = {"status": pure.STATUS_DONE}
    client = mocker.MagicMock()

    result = standup_scheduler.block_task(notion, client, "C_ALERTS", "p1", "24時間放置", "完了済みタスク")

    assert result is False
    notion.update_status.assert_not_called(), "完了済みタスクをBlockedで上書きしている"
    client.chat_postMessage.assert_not_called()


def test_block_task_still_blocks_a_genuinely_stuck_task(mocker):
    """回帰防止: Done以外は従来どおりBlocked化する。"""
    notion = mocker.MagicMock()
    notion.get_task.return_value = {"status": pure.STATUS_IN_PROGRESS}
    client = mocker.MagicMock()

    result = standup_scheduler.block_task(notion, client, "C_ALERTS", "p1", "24時間放置", "止まっているタスク")

    assert result is True
    notion.update_status.assert_called_once_with("p1", pure.STATUS_BLOCKED)


def test_block_task_still_skips_already_blocked(mocker):
    """回帰防止: 既にBlockedなら二重アラートしない(C-5)。"""
    notion = mocker.MagicMock()
    notion.get_task.return_value = {"status": pure.STATUS_BLOCKED}
    client = mocker.MagicMock()

    assert standup_scheduler.block_task(notion, client, "C_ALERTS", "p1", "理由") is False
    notion.update_status.assert_not_called()


def test_gc_rechecks_timer_state_before_blocking(mocker):
    """GC側でも block_task 直前にタイマー状態を再確認する。
    スナップショット取得後に完了された場合、Blocked化そのものを行わない
    (block_task側のDoneガードと二重の防御にする)。"""
    page_id = "p-gc-race"
    old_start = (datetime.now(TZ) - timedelta(hours=25)).isoformat()
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running", "channel": "C1", "thread_ts": "1.1", "message_ts": "1.1",
        "task_name": "放置タスク", "current_start": old_start, "segments": [],
    }

    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}
    mocker.patch.object(agent.notion, "get_task", return_value={"status": pure.STATUS_IN_PROGRESS})

    # スナップショット取得後・block_task呼び出し前に、ユーザーが[完了]を押した状況を
    # block_task自身のside_effectとして再現する(GCが再確認していれば呼ばれない)。
    def _should_not_be_called(*args, **kwargs):
        raise AssertionError("完了済みになったタイマーに対してBlocked化を試みている")

    def _complete_before_block(*args, **kwargs):
        return True

    mocker.patch.object(standup_scheduler, "block_task", side_effect=_complete_before_block)
    # GCがスナップショットを取った直後に完了させる
    with agent.state_lock():
        agent.STATE["timers"][page_id]["state"] = "running"

    original_snapshot = agent._is_timer_abandoned

    def _mark_done_then_judge(entry, now):
        result = original_snapshot(entry, now)
        if result:
            with agent.state_lock():
                agent.STATE["timers"][page_id]["state"] = "done"
        return result

    mocker.patch.object(agent, "_is_timer_abandoned", side_effect=_mark_done_then_judge)
    mocker.patch.object(standup_scheduler, "block_task", side_effect=_should_not_be_called)

    agent._gc_long_running_timers(client)
