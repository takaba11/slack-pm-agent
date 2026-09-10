"""G-1: 書き込みキューのリプレイ網羅性と、1エントリの例外でキュー全体が
止まらないことの検証。

既存の tests/test_pending_writes.py は update_status しかフラッシュしておらず、
`_execute_notion_op` が知らない op（complete_task）がキューに積まれると
ValueError でフラッシュループごと停止する、という欠陥を検出できていなかった。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import agent
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _queued(op, payload, *, write_id=None, **extra):
    """next_retry_at を過去にしたキューエントリを1件だけ積む。"""
    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    entry = {
        "op": op,
        "payload": payload,
        "channel": "C1",
        "thread_ts": "1.1",
        "attempts": 1,
        "created_at": past,
        "next_retry_at": past,
    }
    entry.update(extra)
    agent.STATE["pending_writes"] = {write_id or f"{op}:p1": entry}
    return write_id or f"{op}:p1"


def _client(mocker):
    c = mocker.MagicMock()
    c.chat_postMessage.return_value = {"ts": "1.1"}
    return c


# ---------------------------------------------------------------------------
# 全 op のリプレイ網羅
# ---------------------------------------------------------------------------

def test_complete_task_op_is_replayable(mocker):
    """G-1本体: complete_task がキューされた場合にリプレイできること。
    修正前は `_execute_notion_op` に分岐が無く ValueError で落ちていた。"""
    spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    _queued(
        "complete_task",
        {
            "page_id": "p1", "start_time": "2026-08-31T09:00:00+09:00",
            "end_time": "2026-08-31T10:00:00+09:00", "actual_mins": 60,
            "break_mins": 5, "actual_source": pure.ACTUAL_SOURCE_TIMER,
        },
    )

    agent._flush_pending_writes(_client(mocker))

    spy.assert_called_once()
    assert spy.call_args.kwargs["actual_mins"] == 60
    assert spy.call_args.kwargs["break_mins"] == 5
    assert spy.call_args.kwargs["actual_source"] == pure.ACTUAL_SOURCE_TIMER
    assert agent.STATE.get("pending_writes") == {}


def test_record_completion_replay_preserves_actual_source(mocker):
    """G-1併記: リプレイ時だけ Actual Source が空欄になっていた。"""
    spy = mocker.patch.object(agent.notion, "record_completion", return_value=None)
    _queued(
        "record_completion",
        {
            "page_id": "p1", "start_time": "2026-08-31T09:00:00+09:00",
            "end_time": "2026-08-31T10:20:00+09:00", "actual_mins": 80,
            "break_mins": None, "actual_source": pure.ACTUAL_SOURCE_SELF_REPORT,
        },
    )

    agent._flush_pending_writes(_client(mocker))

    assert spy.call_args.kwargs["actual_source"] == pure.ACTUAL_SOURCE_SELF_REPORT
    assert spy.call_args.kwargs["break_mins"] is None


def test_create_task_replay_preserves_in_progress_status(mocker):
    """同種の取りこぼし: `_register_new_task` は過去開始時刻のとき
    payload["status"]=In Progress を積むが、リプレイがそれを渡していなかった
    (復旧したタスクだけ Ready に戻ってしまう)。"""
    spy = mocker.patch.object(agent.notion, "create_task", return_value="new-page")
    _queued(
        "create_task",
        {
            "task_name": "t", "due_date": "2026-09-30", "priority": pure.PRIORITY_P1,
            "estimated_mins": 30, "micro_action": "x", "status": agent.STATUS_IN_PROGRESS,
        },
    )

    agent._flush_pending_writes(_client(mocker))

    assert spy.call_args.kwargs["status"] == agent.STATUS_IN_PROGRESS


@pytest.mark.parametrize(
    "op,payload,method",
    [
        ("update_status", {"page_id": "p1", "status": agent.STATUS_DONE}, "update_status"),
        ("update_due_date", {"page_id": "p1", "due_date": "2026-09-30"}, "update_due_date"),
        ("append_pm_feedback", {"page_id": "p1", "text": "x"}, "append_pm_feedback"),
        (
            "update_scheduled_start",
            {"page_id": "p1", "scheduled_start": "2026-09-30T09:00:00+09:00", "time_block": "7:00-12:00"},
            "update_scheduled_start",
        ),
        ("clear_schedule", {"page_id": "p1"}, "clear_schedule"),
    ],
)
def test_every_queued_op_reaches_its_notion_method(mocker, op, payload, method):
    spy = mocker.patch.object(agent.notion, method, return_value=None)
    _queued(op, payload)

    agent._flush_pending_writes(_client(mocker))

    spy.assert_called_once()
    assert agent.STATE.get("pending_writes") == {}


def test_all_write_or_queue_ops_are_replayable():
    """`_write_or_queue` に渡されている op 名がすべて `_execute_notion_op` で
    処理できること(将来 op を増やしたときの取りこぼし防止)。"""
    import re
    from pathlib import Path

    src = Path(agent.__file__).read_text(encoding="utf-8")
    queued_ops = set(re.findall(r'_write_or_queue\(\s*\n?\s*"([a-z_]+)"', src))
    assert queued_ops, "op名を抽出できていない(正規表現の前提が崩れている)"

    handled = set(re.findall(r'if op == "([a-z_]+)"', src))
    missing = queued_ops - handled
    assert not missing, f"_execute_notion_op がリプレイできない op がある: {sorted(missing)}"


# ---------------------------------------------------------------------------
# 1エントリの例外でキュー全体が止まらない
# ---------------------------------------------------------------------------

def test_unknown_op_does_not_stall_the_whole_queue(mocker):
    """未知 op が1件混ざっても、後続のエントリはフラッシュされる。
    修正前は ValueError がループを抜け、後続が永久に処理されなかった。"""
    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    base = {"channel": "C1", "thread_ts": "1.1", "attempts": 1, "created_at": past, "next_retry_at": past}
    agent.STATE["pending_writes"] = {
        "bogus:p0": {"op": "op_that_does_not_exist", "payload": {"page_id": "p0"}, **base},
        "update_status:p1": {"op": "update_status", "payload": {"page_id": "p1", "status": agent.STATUS_DONE}, **base},
    }
    spy = mocker.patch.object(agent.notion, "update_status", return_value=None)
    client = _client(mocker)

    agent._flush_pending_writes(client)

    # 後続エントリは処理される
    spy.assert_called_once()
    # 未知 op はキューに残らず failed_writes へ退避される(無限ループにしない)
    assert "bogus:p0" not in agent.STATE.get("pending_writes", {})
    assert "bogus:p0" in agent.STATE.get("failed_writes", {})
    alerts = [c for c in client.chat_postMessage.call_args_list if c.kwargs.get("channel") == agent.CHANNEL_ALERTS_ID]
    assert alerts, "未知 op の退避が #alerts に通知されていない"


def test_unexpected_exception_in_one_entry_does_not_stall_the_queue(mocker):
    """NotionTaskError 以外の想定外例外でもループが止まらない。"""
    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    base = {"channel": "C1", "thread_ts": "1.1", "attempts": 1, "created_at": past, "next_retry_at": past}
    agent.STATE["pending_writes"] = {
        "update_due_date:pX": {"op": "update_due_date", "payload": {"page_id": "pX", "due_date": "2026-09-30"}, **base},
        "update_status:pY": {"op": "update_status", "payload": {"page_id": "pY", "status": agent.STATUS_DONE}, **base},
    }
    mocker.patch.object(agent.notion, "update_due_date", side_effect=RuntimeError("想定外"))
    status_spy = mocker.patch.object(agent.notion, "update_status", return_value=None)

    agent._flush_pending_writes(_client(mocker))

    status_spy.assert_called_once()
    assert "update_due_date:pX" not in agent.STATE.get("pending_writes", {})
