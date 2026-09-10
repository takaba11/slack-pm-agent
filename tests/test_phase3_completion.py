"""Phase 3項目4: 完了報告のモーダル化。

タイマー計測データがある場合は往復を増やさず即完了する(モーダルを挟まない)。
計測データが無い場合のみモーダルで実績を回収する — 従来はここで
「計測データが見つからないため実績時間は記録されません」と実績を取り逃していた。
テキスト経路(Phase 1のCOMPLETE/REPORT_ACTUAL意図)はfallbackとして維持する。"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _button_body(page_id, channel="C1", thread_ts="1.1"):
    return {
        "actions": [{"value": page_id}],
        "channel": {"id": channel},
        "message": {"ts": thread_ts, "thread_ts": thread_ts},
        "user": {"id": "U1"},
        "trigger_id": "T-complete",
    }


def _completion_values(actual_mins="80", break_mins=None):
    def _wrap(value):
        return {agent.MODAL_ACTION_ID: {"value": value}}

    return {
        agent.MODAL_BLOCK_ACTUAL_MINS: _wrap(actual_mins),
        agent.MODAL_BLOCK_BREAK_MINS: _wrap(break_mins),
    }


def _completion_submit_body(values, page_id="p1", channel="C1", thread_ts="1.1"):
    return {
        "user": {"id": "U1"},
        "view": {
            "state": {"values": values},
            "private_metadata": json.dumps({"page_id": page_id, "channel": channel, "thread_ts": thread_ts}),
        },
    }


def _guard_ok(mocker):
    mocker.patch.object(
        agent.notion, "get_task",
        return_value={
            "status": agent.STATUS_IN_PROGRESS, "slack_user": "U1", "estimated_mins": "60",
            "task_name": "t", "due_date": "2026-09-01", "priority": "P1 (週内必須)", "micro_action": "x",
        },
    )


# ---------------------------------------------------------------------------
# タイマー計測がある場合はモーダルを挟まない(往復を増やさない)
# ---------------------------------------------------------------------------

def test_complete_with_timer_data_skips_modal_and_completes_immediately(mocker):
    page_id = "p-timer"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running", "owner_user_id": "U1", "channel": "C1", "thread_ts": "1.1",
        "message_ts": "1.1", "task_name": "t",
        "current_start": (datetime.now(TZ) - timedelta(minutes=45)).isoformat(), "segments": [],
    }
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_complete(mocker.MagicMock(), _button_body(page_id), client)

    client.views_open.assert_not_called()
    complete_spy.assert_called_once()
    assert complete_spy.call_args.kwargs["actual_source"] == pure.ACTUAL_SOURCE_TIMER


# ---------------------------------------------------------------------------
# 計測データが無い場合はモーダルで実績を回収する
# ---------------------------------------------------------------------------

def test_complete_without_timer_data_opens_completion_modal(mocker):
    page_id = "p-no-timer"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "complete_task")
    client = mocker.MagicMock()

    agent.on_complete(mocker.MagicMock(), _button_body(page_id), client)

    client.views_open.assert_called_once()
    view = client.views_open.call_args.kwargs["view"]
    assert view["callback_id"] == agent.COMPLETE_MODAL_CALLBACK_ID
    block_ids = [b.get("block_id") for b in view["blocks"]]
    assert agent.MODAL_BLOCK_ACTUAL_MINS in block_ids
    assert agent.MODAL_BLOCK_BREAK_MINS in block_ids
    # モーダルを出した時点ではまだ完了を書き込まない
    complete_spy.assert_not_called()


def test_completion_modal_submit_records_actual_mins_as_self_report(mocker):
    page_id = "p-submit"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_complete_modal_submit(
        mocker.MagicMock(), _completion_submit_body(_completion_values("80", "10"), page_id=page_id), client
    )

    complete_spy.assert_called_once()
    kwargs = complete_spy.call_args.kwargs
    assert kwargs["actual_mins"] == 80
    assert kwargs["break_mins"] == 10
    assert kwargs["actual_source"] == pure.ACTUAL_SOURCE_SELF_REPORT


def test_completion_modal_blank_break_mins_records_unknown_not_zero(mocker):
    """休憩時間未入力は「不明」(None)として記録し、0分(=休憩しなかった)と
    混同しない(Phase 2判断2の継続)。"""
    page_id = "p-blank-break"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_complete_modal_submit(
        mocker.MagicMock(), _completion_submit_body(_completion_values("80", None), page_id=page_id), client
    )

    assert complete_spy.call_args.kwargs["break_mins"] is None
    posted = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "休憩: 不明" in posted


def test_completion_modal_explicit_zero_break_is_preserved(mocker):
    """明示的に0と入力された場合は「休憩しなかった」という有意な申告として
    そのまま0を記録する(未入力=不明とは区別する)。"""
    page_id = "p-zero-break"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_complete_modal_submit(
        mocker.MagicMock(), _completion_submit_body(_completion_values("80", "0"), page_id=page_id), client
    )

    assert complete_spy.call_args.kwargs["break_mins"] == 0


def test_completion_modal_rejects_invalid_actual_mins(mocker):
    complete_spy = mocker.patch.object(agent.notion, "complete_task")
    client = mocker.MagicMock()
    ack = mocker.MagicMock()

    agent.on_complete_modal_submit(ack, _completion_submit_body(_completion_values("そのくらい")), client)

    assert ack.call_args.kwargs["response_action"] == "errors"
    assert agent.MODAL_BLOCK_ACTUAL_MINS in ack.call_args.kwargs["errors"]
    complete_spy.assert_not_called()


def test_completion_modal_requires_actual_mins(mocker):
    ack = mocker.MagicMock()
    agent.on_complete_modal_submit(ack, _completion_submit_body(_completion_values(None)), mocker.MagicMock())

    assert ack.call_args.kwargs["response_action"] == "errors"
    assert agent.MODAL_BLOCK_ACTUAL_MINS in ack.call_args.kwargs["errors"]


def test_completion_modal_rejects_negative_break_mins(mocker):
    ack = mocker.MagicMock()
    agent.on_complete_modal_submit(
        ack, _completion_submit_body(_completion_values("80", "-5")), mocker.MagicMock()
    )

    assert ack.call_args.kwargs["response_action"] == "errors"
    assert agent.MODAL_BLOCK_BREAK_MINS in ack.call_args.kwargs["errors"]


def test_complete_falls_back_to_direct_completion_when_modal_cannot_open(mocker):
    """モーダルが開けなくても完了そのものは記録できる(無音のno-opにしない)。"""
    page_id = "p-modal-fail"
    _guard_ok(mocker)
    complete_spy = mocker.patch.object(agent.notion, "update_status", return_value=None)
    client = mocker.MagicMock()
    client.views_open.side_effect = RuntimeError("trigger_id expired")
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_complete(mocker.MagicMock(), _button_body(page_id), client)

    complete_spy.assert_called_once()
    assert client.chat_postMessage.called


# ---------------------------------------------------------------------------
# テキスト経路はfallbackとして維持される(主経路ではないが壊さない)
# ---------------------------------------------------------------------------

def test_text_completion_path_still_works_as_fallback(mocker):
    """Phase 1で実装したテキストでの完了意図は引き続き機能する。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "7001.001", "p-text-fallback"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True}
    _guard_ok(mocker)
    mocker.patch.object(agent.notion, "update_status", return_value=None)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_message(
        {
            "client_msg_id": "ev-7001", "channel": channel, "ts": "7001.002",
            "thread_ts": thread_ts, "user": "U1", "text": "完了",
        },
        client,
    )

    assert agent.STATE[key]["stage"] == "completed"
