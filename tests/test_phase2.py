"""Phase 2着手時にユーザーから追加指示された判断1/判断2の回帰テスト。
Phase 1で確定した状態機械・意図分類の優先順位・Notion書き込み順序には手を
入れていないことを前提に、表示・案内文の追加分のみを検証する。"""
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import agent
import notion_task_client as ntc
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _active_event(channel, thread_ts, ts, text):
    return {
        "client_msg_id": f"ev-{ts}",
        "channel": channel,
        "ts": ts,
        "thread_ts": thread_ts,
        "user": "U1",
        "text": text,
    }


# ---------------------------------------------------------------------------
# 判断1: PAUSE/POSTPONE/CONSULT/STATUS意図でも無反応にしない
# ---------------------------------------------------------------------------

def test_pause_intent_guides_to_actual_pause_button_when_running(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3001.001", "page-guide-pause"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True, "updated_at": agent._iso_now()}
    agent.STATE.setdefault("timers", {})[page_id] = {"state": "running", "channel": channel, "thread_ts": thread_ts}
    client = mocker.MagicMock()

    agent.on_message(_active_event(channel, thread_ts, "3001.002", "休憩します"), client)

    posted = client.chat_postMessage.call_args.kwargs.get("text", "")
    assert "☕ 休憩" in posted
    # 状態は一切変更されていない(表示のみ)
    assert agent.STATE["timers"][page_id]["state"] == "running"
    assert agent.STATE[key]["stage"] == "active"


def test_pause_intent_falls_back_when_pause_button_not_rendered(mocker):
    """timer_state=Noneの(まだ着手していない)ときは休憩ボタン自体が存在しないため、
    ボタン名を名指しせず、状態が合っていない旨を案内する(描画されていないボタンを
    案内しない、1-Cの原則を維持)。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3002.001", "page-guide-pause-2"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True, "updated_at": agent._iso_now()}
    agent.STATE.setdefault("timers", {})[page_id] = {"state": None, "channel": channel, "thread_ts": thread_ts}
    client = mocker.MagicMock()

    agent.on_message(_active_event(channel, thread_ts, "3002.002", "休憩します"), client)

    posted = client.chat_postMessage.call_args.kwargs.get("text", "")
    assert "「" not in posted  # ボタン名を名指ししていない
    assert "休憩を記録できる状態ではありません" in posted


def test_postpone_intent_guides_to_postpone_button(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3003.001", "page-guide-postpone"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True, "updated_at": agent._iso_now()}
    agent.STATE.setdefault("timers", {})[page_id] = {"state": "running", "channel": channel, "thread_ts": thread_ts}
    client = mocker.MagicMock()

    agent.on_message(_active_event(channel, thread_ts, "3003.002", "延期したい"), client)

    posted = client.chat_postMessage.call_args.kwargs.get("text", "")
    assert "⏳ 延期" in posted


def test_consult_intent_guides_to_consult_button(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3004.001", "page-guide-consult"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True, "updated_at": agent._iso_now()}
    agent.STATE.setdefault("timers", {})[page_id] = {"state": "paused", "channel": channel, "thread_ts": thread_ts}
    client = mocker.MagicMock()

    agent.on_message(_active_event(channel, thread_ts, "3004.002", "相談したいことがあります"), client)

    posted = client.chat_postMessage.call_args.kwargs.get("text", "")
    assert "⚠️ 相談" in posted


def test_status_intent_reports_current_state_without_changing_it(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3005.001", "page-guide-status"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "active", "page_id": page_id, "hinted": True, "updated_at": agent._iso_now()}
    now = datetime.now(TZ)
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running",
        "channel": channel,
        "thread_ts": thread_ts,
        "current_start": now.isoformat(),
        "segments": [],
    }
    mocker.patch.object(
        agent.notion,
        "get_task",
        return_value={"task_name": "テスト", "due_date": "2026-09-01", "priority": "P1", "estimated_mins": "30", "micro_action": "x", "status": agent.STATUS_IN_PROGRESS},
    )
    client = mocker.MagicMock()

    agent.on_message(_active_event(channel, thread_ts, "3005.002", "進捗どうなってる?"), client)

    posted = client.chat_postMessage.call_args.kwargs.get("text", "")
    assert "作業中" in posted
    assert agent.STATE[key]["stage"] == "active"
    assert agent.STATE["timers"][page_id]["state"] == "running"


def test_unhandled_intent_guidance_does_not_fire_outside_active_stage(mocker):
    """優先順位/状態機械そのものには手を入れていないことの確認:
    awaiting_bottleneck等、他のステージの挙動は変化しない。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3006.001", "page-no-regress"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_bottleneck", "page_id": page_id, "updated_at": agent._iso_now(),
        "expires_at": agent._awaiting_expires_at(),
    }
    mocker.patch.object(agent.notion, "update_bottleneck", return_value=None)
    mocker.patch.object(agent, "llm", mocker.MagicMock(invoke=mocker.MagicMock(return_value=mocker.MagicMock(content="advice"))))
    client = mocker.MagicMock()

    # "休憩"を含むボトルネック報告文でも、意図分類に乗っ取られずボトルネック処理される。
    agent.on_message(_active_event(channel, thread_ts, "3006.002", "休憩を取ろうとしたら詰まりました"), client)

    assert agent.STATE[key]["stage"] == "active"  # handle_bottleneck_replyが必ずactiveへ戻す


# ---------------------------------------------------------------------------
# 判断2: break_mins=0固定の廃止(0分=休憩なし、という誤った断定を防ぐ)
# ---------------------------------------------------------------------------

def test_record_actual_only_passes_break_mins_none_not_zero(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3007.001", "page-break-none"
    key = agent._key(channel, thread_ts)
    record_spy = mocker.patch.object(agent.notion, "record_completion", return_value=None)
    client = mocker.MagicMock()

    agent._record_actual_only(client, "C1", "1.1", key, page_id, 80)

    args, kwargs = record_spy.call_args
    passed_break_mins = kwargs.get("break_mins", args[4] if len(args) > 4 else None)
    assert passed_break_mins is None


def test_complete_task_flow_actual_mins_override_passes_break_mins_none(mocker):
    """判断1のCOMPLETE直後REPORT_ACTUAL合流経路でも、休憩0分を断定しない。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "3008.001", "page-break-none-2"
    key = agent._key(channel, thread_ts)
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    mocker.patch.object(
        agent.notion, "get_task",
        return_value={"task_name": "t", "due_date": "2026-09-01", "priority": "P1", "estimated_mins": "30", "micro_action": "x"},
    )
    client = mocker.MagicMock()

    agent._complete_task_flow(client, channel, thread_ts, key, page_id, actual_mins_override=80)

    assert complete_spy.call_args.kwargs.get("break_mins") is None
    posted_texts = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "休憩: 不明" in posted_texts
    assert "休憩: 0分" not in posted_texts


def test_notion_record_completion_omits_break_mins_property_when_none():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: {
        "Start Time": {}, "End Time": {}, "Actual Mins": {}, "Break Mins": {},
    }
    client._call_with_retry = MagicMock(return_value=None)

    client.record_completion("p1", "2026-08-25T09:00:00+09:00", "2026-08-25T10:00:00+09:00", 60, None)

    _, kwargs = client._call_with_retry.call_args
    assert "Break Mins" not in kwargs["properties"]
    assert "Actual Mins" in kwargs["properties"]


def test_notion_complete_task_omits_break_mins_property_when_none():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: {
        "Status": {}, "Start Time": {}, "End Time": {}, "Actual Mins": {}, "Break Mins": {},
    }
    client._call_with_retry = MagicMock(return_value=None)

    client.complete_task(
        "p1", start_time="2026-08-25T09:00:00+09:00", end_time="2026-08-25T10:00:00+09:00",
        actual_mins=60, break_mins=None,
    )

    _, kwargs = client._call_with_retry.call_args
    assert "Break Mins" not in kwargs["properties"]
    assert "Actual Mins" in kwargs["properties"]
    assert kwargs["properties"]["Status"]["status"]["name"] == agent.STATUS_DONE


def test_format_accuracy_report_shows_unknown_when_break_mins_none():
    text = pure._format_accuracy_report(30, 45, None, 0.20)
    assert "休憩: 不明" in text
    assert "休憩: 0分" not in text


# ---------------------------------------------------------------------------
# 判断2: Actual Source(timer/self_report)の追加
# ---------------------------------------------------------------------------

_ACTUAL_SOURCE_SCHEMA = {
    "Status": {}, "Start Time": {}, "End Time": {}, "Actual Mins": {}, "Break Mins": {},
    "Actual Source": {},
}


def test_notion_complete_task_writes_actual_source_when_provided():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: dict(_ACTUAL_SOURCE_SCHEMA)
    client._call_with_retry = MagicMock(return_value=None)

    client.complete_task(
        "p1", start_time="2026-08-25T09:00:00+09:00", end_time="2026-08-25T10:00:00+09:00",
        actual_mins=60, break_mins=10, actual_source=pure.ACTUAL_SOURCE_TIMER,
    )

    _, kwargs = client._call_with_retry.call_args
    assert kwargs["properties"]["Actual Source"]["select"]["name"] == "timer"


def test_notion_complete_task_omits_actual_source_when_none():
    """既存行を一括で埋め戻さない: actual_source未指定なら書き込み自体をスキップする。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: dict(_ACTUAL_SOURCE_SCHEMA)
    client._call_with_retry = MagicMock(return_value=None)

    client.complete_task(
        "p1", start_time="2026-08-25T09:00:00+09:00", end_time="2026-08-25T10:00:00+09:00", actual_mins=60,
    )

    _, kwargs = client._call_with_retry.call_args
    assert "Actual Source" not in kwargs["properties"]


def test_notion_complete_task_without_actual_mins_never_writes_actual_source():
    """完了はしたが計測データが無い(Statusのみ書く)分岐では、そもそもActual Source
    を書く余地が無い(actual_mins無しでは出所を語れない)ことを構造的に保証する。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: dict(_ACTUAL_SOURCE_SCHEMA)
    client._call_with_retry = MagicMock(return_value=None)

    client.complete_task("p1", actual_source=pure.ACTUAL_SOURCE_TIMER)  # 呼び出し側の誤用を想定

    _, kwargs = client._call_with_retry.call_args
    assert "Actual Source" not in kwargs["properties"]
    assert kwargs["properties"] == {"Status": {"status": {"name": agent.STATUS_DONE}}}


def test_notion_record_completion_writes_self_report_actual_source():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: dict(_ACTUAL_SOURCE_SCHEMA)
    client._call_with_retry = MagicMock(return_value=None)

    client.record_completion(
        "p1", "2026-08-25T09:00:00+09:00", "2026-08-25T10:20:00+09:00", 80,
        actual_source=pure.ACTUAL_SOURCE_SELF_REPORT,
    )

    _, kwargs = client._call_with_retry.call_args
    assert kwargs["properties"]["Actual Source"]["select"]["name"] == "self_report"


def test_complete_task_flow_measured_by_real_timer_uses_timer_source(mocker):
    """実タイマー計測での完了はActual Source=timerで記録される。"""
    channel, thread_ts, page_id = "C1", "1.1", "page-source-timer"
    key = agent._key(channel, thread_ts)
    now = datetime.now(TZ)
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running", "channel": channel, "thread_ts": thread_ts, "message_ts": "1.1",
        "task_name": "t", "current_start": (now - timedelta(minutes=30)).isoformat(), "segments": [],
    }
    complete_spy = mocker.patch.object(agent.notion, "complete_task", return_value=None)
    mocker.patch.object(
        agent.notion, "get_task",
        return_value={"task_name": "t", "due_date": "2026-09-01", "priority": "P1", "estimated_mins": "30", "micro_action": "x"},
    )
    client = mocker.MagicMock()

    agent._complete_task_flow(client, channel, thread_ts, key, page_id)

    assert complete_spy.call_args.kwargs.get("actual_source") == pure.ACTUAL_SOURCE_TIMER


def test_record_actual_only_uses_self_report_source(mocker):
    channel, thread_ts, page_id = "C1", "1.1", "page-source-self"
    key = agent._key(channel, thread_ts)
    record_spy = mocker.patch.object(agent.notion, "record_completion", return_value=None)
    client = mocker.MagicMock()

    agent._record_actual_only(client, channel, thread_ts, key, page_id, 80)

    assert record_spy.call_args.kwargs.get("actual_source") == pure.ACTUAL_SOURCE_SELF_REPORT


def test_validate_schema_warns_when_actual_source_options_missing():
    """判断2: Actual Sourceプロパティが未作成/選択肢不足でも例外にはせず、
    起動時チェックが警告として検出する(既存のStatus/Priority検証と同型)。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    schema = dict(_ACTUAL_SOURCE_SCHEMA)
    schema["Actual Source"] = {
        "type": "select",
        "select": {"options": [{"name": "timer"}]},  # self_reportが無い
    }
    client._schema_properties = lambda: schema

    issues = client.validate_schema()

    assert any("self_report" in issue for issue in issues)


def test_validate_schema_does_not_raise_when_actual_source_property_entirely_missing():
    """ユーザーがまだNotion UIから`Actual Source`を作成していない間、
    validate_schema()は例外を投げず、警告リストに含めるだけで起動を止めない
    (main()はvalidate_schema()の戻り値をチェックせずそのまま次の処理に進む
    実装のため、警告はログに残るのみで起動継続する)。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    schema_without_actual_source = {
        k: v for k, v in _ACTUAL_SOURCE_SCHEMA.items() if k != "Actual Source"
    }
    client._schema_properties = lambda: schema_without_actual_source

    issues = client.validate_schema()  # 例外を投げないこと自体がアサーション

    assert any("Actual Source" in issue for issue in issues)
    assert isinstance(issues, list)


def test_main_stops_before_jobs_when_schema_is_invalid(mocker):
    """The requested strict startup gate intentionally replaces warn-and-continue."""
    mocker.patch.object(agent.Settings, "from_env")
    mocker.patch.object(agent, "configure")
    mocker.patch.object(agent, "app")
    agent.notion.validate_schema.side_effect = ntc.NotionTaskError("bad schema")
    start = mocker.patch.object(agent.standup_scheduler, "start")
    import pytest
    with pytest.raises(ntc.NotionTaskError, match="bad schema"):
        agent.main()
    agent.notion.validate_schema.assert_called_once_with(strict=True)
    start.assert_not_called()
