"""Phase 1(claude_code_prompt.md)の各サブ項目(1-A/1-B/1-C/1-D)の受入基準に
明記されている、R-01〜R-06とは別枠の個別テスト群。"""
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import agent
import notion_task_client as ntc
import pure

TZ = ZoneInfo("Asia/Tokyo")
AGENT_SRC = Path(agent.__file__).read_text(encoding="utf-8")
PURE_SRC = Path(pure.__file__).read_text(encoding="utf-8")
NTC_SRC = Path(ntc.__file__).read_text(encoding="utf-8")


def _base_pending_task(**overrides):
    # G-17: 締切を固定日付("2026-08-30")にしていたため、テスト側が
    # `datetime.now(TZ) + timedelta(hours=2)` のように現在時刻から開始時刻を作ると、
    # (a) 実行日が 2026-08-30 を過ぎた時点で常に「締切超過」で弾かれ、
    # (b) それ以前でも 22:00 以降は now+2h が翌日になって弾かれる、
    # という時限爆弾になっていた。締切は実行時刻から算出する。
    # 開始時刻に数時間先を使うテストが日跨ぎしても超過しないよう、余裕を持って翌々日にする。
    task = {
        "task_name": "テストタスク",
        "due_date": (datetime.now(TZ) + timedelta(days=2)).strftime("%Y-%m-%d"),
        "priority": pure.PRIORITY_P1,
        "estimated_mins": 30,
        "micro_action": "着手アクション",
        "pm_feedback": "",
    }
    task.update(overrides)
    return task


def _client_stub(mocker):
    client = mocker.MagicMock()
    client.auth_test.return_value = {"user_id": "UBOT"}
    client.conversations_replies.return_value = {"messages": [], "has_more": False}
    client.chat_postMessage.return_value = {"ts": "9.9"}
    return client


# ===========================================================================
# 1-A: 意図分類 / awaiting_*のライフサイクル
# ===========================================================================

def test_awaiting_start_time_cleared_on_registration_success(mocker):
    """Notion登録の成功時、stageはawaiting_start_timeに残らずactiveへ遷移する。"""
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "2001.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "pending_task": _base_pending_task(),
        "updated_at": agent._iso_now(),
        "expires_at": agent._awaiting_expires_at(),
    }
    client = _client_stub(mocker)
    future = datetime.now(TZ) + timedelta(hours=2)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=future.isoformat(), pm_response="OK")
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(agent.notion, "create_task", return_value="new-page-id")

    agent.handle_start_time_reply(client, channel, thread_ts, key, "14時から", "U1")

    assert agent.STATE[key]["stage"] != "awaiting_start_time"
    assert agent.STATE[key]["stage"] == "active"


def test_awaiting_start_time_cleared_on_registration_exception(mocker):
    """Notion登録が例外で失敗した場合も、awaiting_start_timeに無期限に残らない
    (明示的な失敗通知のうえでクリアされる)。"""
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "2002.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "pending_task": _base_pending_task(),
        "updated_at": agent._iso_now(),
        "expires_at": agent._awaiting_expires_at(),
    }
    client = _client_stub(mocker)
    future = datetime.now(TZ) + timedelta(hours=2)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=future.isoformat(), pm_response="OK")
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(
        agent.notion, "create_task", side_effect=ntc.NotionTaskError("恒久的な検証エラー", code="validation_error")
    )

    agent.handle_start_time_reply(client, channel, thread_ts, key, "14時から", "U1")

    assert agent.STATE.get(key, {}).get("stage") != "awaiting_start_time"
    assert client.chat_postMessage.called
    posted_texts = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "失敗" in posted_texts


@pytest.mark.parametrize(
    "stage,extra_state",
    [
        ("awaiting_start_time", {"pending_task": _base_pending_task()}),
        ("awaiting_bottleneck", {}),
        ("awaiting_postpone", {}),
    ],
)
def test_cancel_input_escapes_every_awaiting_stage(mocker, stage, extra_state):
    """1-A項目3: 「取消」はすべてのawaiting_*から脱出できる。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, f"2003.{stage}", "page-cancel"
    key = agent._key(channel, thread_ts)
    state = {"stage": stage, "page_id": page_id, "updated_at": agent._iso_now(), "expires_at": agent._awaiting_expires_at()}
    state.update(extra_state)
    agent.STATE[key] = state
    client = _client_stub(mocker)

    event = {
        "client_msg_id": f"ev-cancel-{stage}",
        "channel": channel,
        "ts": f"2003.{stage}.002",
        "thread_ts": thread_ts,
        "user": "U1",
        "text": "取消",
    }
    agent.on_message(event, client)

    assert agent.STATE[key]["stage"] != stage
    assert client.chat_postMessage.called


@pytest.mark.parametrize(
    "handler_name,expected_page_key",
    [("on_consult", "page_id"), ("on_postpone", "page_id")],
)
def test_button_triggered_awaiting_stage_sets_expires_at(mocker, handler_name, expected_page_key):
    """1-A項目3: awaiting_bottleneck/awaiting_postponeへ入る際もexpires_atが
    設定される(タイムアウトで抜けられることの前提)。"""
    page_id = f"page-{handler_name}"
    mocker.patch.object(
        agent.notion, "get_task", return_value={"status": agent.STATUS_IN_PROGRESS, "slack_user": "U1"}
    )
    client = mocker.MagicMock()
    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U1"},
    }
    ack = mocker.MagicMock()
    getattr(agent, handler_name)(ack, body, client)

    key = agent._key("C1", "1.1")
    assert agent.STATE[key].get("expires_at"), f"{handler_name}後にexpires_atが設定されていない"


def test_awaiting_stage_times_out_after_30_minutes(mocker):
    """1-A項目3: 30分経過したawaiting_*は、キーワード無しでも次のメッセージ到達時に
    タイムアウトとして自動解除される。"""
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "2005.001", "page-timeout"
    key = agent._key(channel, thread_ts)
    stale_expiry = (datetime.now(TZ) - timedelta(minutes=1)).isoformat()
    agent.STATE[key] = {
        "stage": "awaiting_bottleneck",
        "page_id": page_id,
        "updated_at": agent._iso_now(),
        "expires_at": stale_expiry,
    }
    client = _client_stub(mocker)
    event = {
        "client_msg_id": "ev-timeout",
        "channel": channel,
        "ts": "2005.002",
        "thread_ts": thread_ts,
        "user": "U1",
        "text": "何かの遅れた返信",
    }

    agent.on_message(event, client)

    assert agent.STATE[key]["stage"] != "awaiting_bottleneck"
    posted_texts = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "タイムアウト" in posted_texts


def test_past_start_time_accepted_as_already_started(mocker):
    """1-A項目4: 過去の開始時刻は却下されず、Status=In Progress・タイマーrunningとして
    「すでに着手済み」で受理される。"""
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "2004.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "pending_task": _base_pending_task(),
        "updated_at": agent._iso_now(),
        "expires_at": agent._awaiting_expires_at(),
    }
    client = _client_stub(mocker)
    past = datetime.now(TZ) - timedelta(hours=1)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=past.isoformat(), pm_response="OK")
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    create_task_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-past-start")

    agent.handle_start_time_reply(client, channel, thread_ts, key, "1時間前から", "U1")

    assert create_task_spy.call_args.kwargs.get("status") == agent.STATUS_IN_PROGRESS
    assert agent.STATE["timers"]["page-past-start"]["state"] == "running"
    posted_texts = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "既に過ぎています" not in posted_texts


# ===========================================================================
# 1-B: 全アクションハンドラが可視出力を返す
# ===========================================================================

_ACTION_HANDLERS = [
    (action_id, handler) for kind, action_id, handler in agent._HANDLER_REGISTRATIONS if kind == "action"
]


@pytest.mark.parametrize("action_id,handler", _ACTION_HANDLERS, ids=[a for a, _ in _ACTION_HANDLERS])
def test_every_action_handler_returns_visible_output_on_unexpected_exception(mocker, action_id, handler):
    """1-B: `_guard_button`より後ろで何が起きても(想定外の例外含め)、ユーザーには
    必ず可視の応答が返る(サイレントno-opの再発防止、ハンドラを列挙して網羅)。"""
    mocker.patch.object(agent, "_guard_button", side_effect=RuntimeError("想定外の内部エラー"))
    body = {
        "actions": [{"value": "p1"}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U1"},
    }
    ack = mocker.MagicMock()
    client = mocker.MagicMock()

    handler(ack, body, client)

    assert client.chat_postEphemeral.called or client.chat_postMessage.called, (
        f"{action_id} が想定外の例外時に無音のno-opになっている"
    )


def test_guard_button_falsy_check_pattern_absent():
    """1-B: `if not _guard_button(...)` (空文字列を誤ってNoneと同一視するバグ)が
    復活していないことをソース上で確認する。"""
    assert "if not _guard_button" not in AGENT_SRC


# ===========================================================================
# 1-C: 状態取得の単一化 / ボタン名の動的生成
# ===========================================================================

def _function_source(name: str) -> str:
    match = re.search(rf"\ndef {name}\(.*?\n(?=\ndef |\Z)", AGENT_SRC, re.S)
    assert match, f"{name} の定義が見つからない"
    return match.group(0)


def test_card_render_and_reminder_share_single_state_getter():
    """1-C: カード描画(_rerender_card)とリマインダ抑止判定(_process_reminder_entry)が
    同じ単一の状態取得関数(_current_effective_state)を経由していることをソース上で
    確認する。"""
    assert "_current_effective_state(" in _function_source("_rerender_card")
    assert "_current_effective_state(" in _function_source("_process_reminder_entry")


def test_reminder_message_omits_button_name_when_not_rendered(mocker):
    """1-C項目3: 実際には描画されないボタンの名前を本文で案内しない。
    _card_action_elementsが(異常系として)何も返さない状況をシミュレートし、
    リマインダ本文が「▶ 着手」を名指ししないことを検証する。"""
    mocker.patch.object(agent, "_card_action_elements", return_value=[])
    assert agent._button_label_hint(None, "start_task") == ""

    page_id = "page-1c"
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_READY})
    client = mocker.MagicMock()
    now = datetime.now(TZ)
    entry = {
        "kind": "start_reminder",
        "page_id": page_id,
        "channel": "C1",
        "thread_ts": "1.1",
        "task_name": "テスト",
        "micro_action": "x",
        "run_at": now.isoformat(),
    }
    agent._process_reminder_entry(client, f"reminder:{page_id}", entry, now)

    posted_texts = " ".join(c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list)
    assert "「▶ 着手」" not in posted_texts


def test_gc_long_running_timer_rerenders_card_before_hinting_button(mocker):
    """1-C: 放置GCでabandoned化した直後にカードを再描画してから案内する
    (再描画しないと、案内文が指すボタンとカードの実際のボタンが食い違う)。"""
    page_id = "page-gc"
    old_start = (datetime.now(TZ) - timedelta(hours=25)).isoformat()
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running",
        "channel": "C1",
        "thread_ts": "1.1",
        "message_ts": "1.1",
        "task_name": "放置タスク",
        "current_start": old_start,
        "segments": [],
    }
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_IN_PROGRESS})
    mocker.patch.object(agent.standup_scheduler, "block_task", return_value=True)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent._gc_long_running_timers(client)

    assert client.chat_update.called, "abandoned化後にカードが再描画されていない"


# ===========================================================================
# 1-D: 経過時間の計算・表示 / naive datetime排除
# ===========================================================================

def test_elapsed_time_over_24_hours_formats_as_hours_and_minutes():
    start = datetime(2026, 8, 20, 9, 0, tzinfo=TZ)
    now = datetime(2026, 8, 21, 10, 30, tzinfo=TZ)  # 25時間30分後
    entry = {"state": "running", "current_start": start.isoformat(), "segments": []}

    status_line = agent._timer_status_line("running", entry, now)

    assert "25時間30分" in status_line


def test_no_naive_datetime_now_calls_remain():
    """1-D: `datetime.now()`(タイムゾーン指定なし)の*実際の呼び出し*がコード内に
    残っていないことを確認する。ast経由で呼び出し式のみを見るため、docstring内で
    「datetime.now()は使わない」のように地の文として言及している箇所は誤検出しない。"""
    import ast

    for name, src in (("agent.py", AGENT_SRC), ("pure.py", PURE_SRC), ("notion_task_client.py", NTC_SRC)):
        tree = ast.parse(src, filename=name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_datetime_now = (
                isinstance(func, ast.Attribute)
                and func.attr == "now"
                and isinstance(func.value, ast.Name)
                and func.value.id == "datetime"
            )
            if is_datetime_now:
                assert node.args or node.keywords, (
                    f"{name}:{node.lineno} で引数なしのnaiveなdatetime.now()が呼ばれている"
                )
