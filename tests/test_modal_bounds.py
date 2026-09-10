"""G-15: 完了報告・見積もりモーダルの分数に上限が無く、ack後に落ちて無言で失敗する。

`validate_completion_modal_fields` / `validate_task_modal_fields` は `<= 0` しか
弾いていない。`actual_mins="99999999999999999999"` は検証を通過し、
`_complete_task_flow` の `now - timedelta(minutes=actual_mins_override)` が
OverflowError になる。`on_complete_modal_submit` は既に `ack()` 済みで、かつ
`_safe_button_handler` で包まれていないため、モーダルは正常に閉じ、タスクは完了せず、
エラーも表示されない。"""
import agent
import pure


def _completion_values(actual_mins="80", break_mins=None):
    def _wrap(v):
        return {agent.MODAL_ACTION_ID: {"value": v}}

    return {
        agent.MODAL_BLOCK_ACTUAL_MINS: _wrap(actual_mins),
        agent.MODAL_BLOCK_BREAK_MINS: _wrap(break_mins),
    }


def _completion_body(values, page_id="p1"):
    import json
    return {
        "user": {"id": "U1"},
        "view": {
            "state": {"values": values},
            "private_metadata": json.dumps({"page_id": page_id, "channel": "C1", "thread_ts": "1.1"}),
        },
    }


def _task_values(estimated_mins="30"):
    def _wrap(v):
        return {agent.MODAL_ACTION_ID: v}

    return {
        agent.MODAL_BLOCK_TASK_NAME: _wrap({"value": "t"}),
        agent.MODAL_BLOCK_DUE_DATE: _wrap({"selected_date": "2026-09-30"}),
        agent.MODAL_BLOCK_PRIORITY: _wrap({"selected_option": {"value": pure.PRIORITY_P2}}),
        agent.MODAL_BLOCK_ESTIMATED_MINS: _wrap({"value": estimated_mins}),
        agent.MODAL_BLOCK_MICRO_ACTION: _wrap({"value": None}),
        agent.MODAL_BLOCK_START_DATE: _wrap({"selected_date": None}),
        agent.MODAL_BLOCK_START_TIME: _wrap({"selected_time": None}),
    }


# ---------------------------------------------------------------------------
# バリデータの上限
# ---------------------------------------------------------------------------

def test_completion_actual_mins_has_an_upper_bound():
    errors = pure.validate_completion_modal_fields({"actual_mins": "99999999999999999999", "break_mins": None})
    assert agent.MODAL_BLOCK_ACTUAL_MINS in errors


def test_completion_break_mins_has_an_upper_bound():
    errors = pure.validate_completion_modal_fields({"actual_mins": "60", "break_mins": "99999999999999999999"})
    assert agent.MODAL_BLOCK_BREAK_MINS in errors


def test_estimated_mins_has_an_upper_bound():
    fields = {
        "task_name": "t", "due_date": "2026-09-30", "priority": pure.PRIORITY_P2,
        "estimated_mins": "99999999999999999999", "micro_action": None,
        "start_date": None, "start_time": None,
    }
    errors = pure.validate_task_modal_fields(fields)
    assert agent.MODAL_BLOCK_ESTIMATED_MINS in errors


def test_realistic_values_are_still_accepted():
    """回帰防止: 現実的な値は通す。"""
    assert pure.validate_completion_modal_fields({"actual_mins": "480", "break_mins": "60"}) == {}
    fields = {
        "task_name": "t", "due_date": "2026-09-30", "priority": pure.PRIORITY_P2,
        "estimated_mins": "1440", "micro_action": None, "start_date": None, "start_time": None,
    }
    assert pure.validate_task_modal_fields(fields) == {}


# ---------------------------------------------------------------------------
# ack 後に落ちて無言にならないこと
# ---------------------------------------------------------------------------

def test_oversized_actual_mins_is_rejected_in_modal_not_silently(mocker):
    complete_spy = mocker.patch.object(agent.notion, "complete_task")
    ack = mocker.MagicMock()

    agent.on_complete_modal_submit(
        ack, _completion_body(_completion_values("99999999999999999999")), mocker.MagicMock()
    )

    assert ack.call_args.kwargs.get("response_action") == "errors", (
        "モーダル内エラーとして返していない(ack後に落ちて無言失敗する)"
    )
    complete_spy.assert_not_called()


def test_view_submission_handler_never_fails_silently(mocker):
    """検証を通過した後に想定外の例外が起きても、ユーザーに何か見える形で返す。"""
    mocker.patch.object(agent, "_complete_task_flow", side_effect=RuntimeError("想定外"))
    client = mocker.MagicMock()
    ack = mocker.MagicMock()

    agent.on_complete_modal_submit(ack, _completion_body(_completion_values("80")), client)

    assert client.chat_postEphemeral.called or client.chat_postMessage.called, (
        "view submission で想定外の例外が起きたときに無反応になっている"
    )


def test_task_modal_submission_never_fails_silently(mocker):
    mocker.patch.object(agent, "_register_new_task", side_effect=RuntimeError("想定外"))
    client = mocker.MagicMock()
    client.chat_postMessage.return_value = {"ts": "1.1"}
    ack = mocker.MagicMock()
    body = {
        "user": {"id": "U1"},
        "view": {"state": {"values": _task_values()}, "private_metadata": ""},
    }

    agent.on_task_modal_submit(ack, body, client)

    assert client.chat_postEphemeral.called or client.chat_postMessage.called
