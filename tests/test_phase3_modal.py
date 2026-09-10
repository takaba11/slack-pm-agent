"""Phase 3の本体: `/task` スラッシュコマンド + モーダル(項目1)、
推定+承認(項目2)、開始日の「今日」決め打ち廃止(項目5)、解釈変更の明示(項目6)。

実機で観測された「登録完了まで 14:28→14:34 の6分」(観測11)を潰すことが目的。
状態機械・意図分類の優先順位・Notion書き込み順序(Phase 1)、表示層の設計(Phase 2)
には手を入れていない。"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _client_stub(mocker):
    client = mocker.MagicMock()
    client.auth_test.return_value = {"user_id": "UBOT"}
    client.conversations_replies.return_value = {"messages": [], "has_more": False}
    client.chat_postMessage.return_value = {"ts": "9.9"}
    return client


def _modal_values(
    *, task_name="講師リスト100件をExcelに作成し完了させる", due_date="2026-09-01",
    priority=pure.PRIORITY_P0, estimated_mins="30", micro_action="Excelを開き見出しを入力する",
    start_date=None, start_time=None,
):
    def _wrap(payload):
        return {agent.MODAL_ACTION_ID: payload}

    return {
        agent.MODAL_BLOCK_TASK_NAME: _wrap({"value": task_name}),
        agent.MODAL_BLOCK_DUE_DATE: _wrap({"selected_date": due_date}),
        agent.MODAL_BLOCK_PRIORITY: _wrap(
            {"selected_option": {"value": priority}} if priority else {"selected_option": None}
        ),
        agent.MODAL_BLOCK_ESTIMATED_MINS: _wrap({"value": estimated_mins}),
        agent.MODAL_BLOCK_MICRO_ACTION: _wrap({"value": micro_action}),
        agent.MODAL_BLOCK_START_DATE: _wrap({"selected_date": start_date}),
        agent.MODAL_BLOCK_START_TIME: _wrap({"selected_time": start_time}),
    }


def _submit_body(values, *, private_metadata=""):
    return {
        "user": {"id": "U1"},
        "view": {"state": {"values": values}, "private_metadata": private_metadata},
    }


# ---------------------------------------------------------------------------
# 項目1: /task スラッシュコマンド + モーダル(1回の送信で登録完了)
# ---------------------------------------------------------------------------

def test_task_command_opens_modal(mocker):
    client = mocker.MagicMock()
    ack = mocker.MagicMock()
    body = {"trigger_id": "T123", "text": "", "user_id": "U1", "channel_id": "C1"}

    agent.on_task_command(ack, body, client)

    ack.assert_called_once()
    client.views_open.assert_called_once()
    view = client.views_open.call_args.kwargs["view"]
    assert view["callback_id"] == agent.TASK_MODAL_CALLBACK_ID
    block_ids = [b["block_id"] for b in view["blocks"]]
    for required_block in (
        agent.MODAL_BLOCK_TASK_NAME, agent.MODAL_BLOCK_DUE_DATE, agent.MODAL_BLOCK_PRIORITY,
        agent.MODAL_BLOCK_ESTIMATED_MINS, agent.MODAL_BLOCK_MICRO_ACTION,
        agent.MODAL_BLOCK_START_DATE, agent.MODAL_BLOCK_START_TIME,
    ):
        assert required_block in block_ids


def test_task_command_prefills_task_name_from_argument(mocker):
    client = mocker.MagicMock()
    agent.on_task_command(mocker.MagicMock(), {"trigger_id": "T", "text": "資料を作る", "user_id": "U1"}, client)

    view = client.views_open.call_args.kwargs["view"]
    name_block = next(b for b in view["blocks"] if b["block_id"] == agent.MODAL_BLOCK_TASK_NAME)
    assert name_block["element"]["initial_value"] == "資料を作る"


def test_modal_submit_registers_task_in_a_single_submission(mocker):
    """モーダル1回の送信でNotion登録・カード投稿まで完了する(実機の6分往復の解消)。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-modal-1")
    client = _client_stub(mocker)
    ack = mocker.MagicMock()
    future = datetime.now(TZ) + timedelta(hours=3)
    values = _modal_values(
        start_date=future.strftime("%Y-%m-%d"), start_time=future.strftime("%H:%M"),
        due_date=future.strftime("%Y-%m-%d"),
    )

    agent.on_task_modal_submit(ack, _submit_body(values), client)

    ack.assert_called_once_with()  # エラー無しのack
    create_spy.assert_called_once()
    assert create_spy.call_args.kwargs["estimated_mins"] == 30
    assert any(c.kwargs.get("blocks") for c in client.chat_postMessage.call_args_list)


def test_modal_submit_returns_block_errors_and_does_not_register(mocker):
    create_spy = mocker.patch.object(agent.notion, "create_task")
    client = _client_stub(mocker)
    ack = mocker.MagicMock()
    values = _modal_values(micro_action=None, start_date=None, start_time=None)  # P0なのに未入力

    agent.on_task_modal_submit(ack, _submit_body(values), client)

    create_spy.assert_not_called()
    assert ack.call_args.kwargs["response_action"] == "errors"
    errors = ack.call_args.kwargs["errors"]
    assert agent.MODAL_BLOCK_MICRO_ACTION in errors
    assert agent.MODAL_BLOCK_START_DATE in errors


def test_modal_submit_rejects_non_numeric_estimate(mocker):
    client = _client_stub(mocker)
    ack = mocker.MagicMock()

    agent.on_task_modal_submit(ack, _submit_body(_modal_values(estimated_mins="そのくらい")), client)

    assert ack.call_args.kwargs["response_action"] == "errors"
    assert agent.MODAL_BLOCK_ESTIMATED_MINS in ack.call_args.kwargs["errors"]


def test_modal_p2_registers_without_scheduled_start(mocker):
    """P2は稼働開始が必須ではないため、日時未指定でもそのまま登録できる。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-p2")
    client = _client_stub(mocker)
    ack = mocker.MagicMock()
    values = _modal_values(
        priority=pure.PRIORITY_P2, micro_action=None, estimated_mins="15",
        start_date=None, start_time=None,
    )

    agent.on_task_modal_submit(ack, _submit_body(values), client)

    ack.assert_called_once_with()
    create_spy.assert_called_once()
    assert create_spy.call_args.kwargs["scheduled_start"] is None
    assert create_spy.call_args.kwargs["estimated_mins"] == 15


# ---------------------------------------------------------------------------
# 項目5: 開始日の「今日」決め打ちを廃止(datepickerで日跨ぎを指定できる)
# ---------------------------------------------------------------------------

def test_modal_accepts_start_date_different_from_today(mocker):
    """締切が翌日以降のタスクでも、稼働開始日をdatepickerで自由に指定できる。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-tomorrow")
    client = _client_stub(mocker)
    tomorrow = datetime.now(TZ) + timedelta(days=1)
    values = _modal_values(
        due_date=(tomorrow + timedelta(days=1)).strftime("%Y-%m-%d"),
        start_date=tomorrow.strftime("%Y-%m-%d"), start_time="09:00",
    )

    agent.on_task_modal_submit(mocker.MagicMock(), _submit_body(values), client)

    scheduled = create_spy.call_args.kwargs["scheduled_start"]
    assert scheduled.startswith(tomorrow.strftime("%Y-%m-%d"))
    assert "T09:00" in scheduled


def test_build_scheduled_start_iso_handles_cross_day_without_text_parsing():
    iso = pure.build_scheduled_start_iso("2026-09-02", "00:30", TZ)
    assert iso.startswith("2026-09-02T00:30")


# ---------------------------------------------------------------------------
# 項目2: 推定 + 承認(推定根拠の併記、承認ボタン1回で登録完了)
# ---------------------------------------------------------------------------

def _ready_extraction(**overrides):
    kwargs = dict(
        is_ready=True,
        task_name="講師リストを作成する",
        due_date="2026-09-01",
        priority=pure.PRIORITY_P1,
        estimated_mins=30,
        pm_response="確認しました。",
        inferred_fields={"estimated_mins": "14:30開始+30分から算出"},
    )
    kwargs.update(overrides)
    return agent.TaskExtraction(**kwargs)


def test_inferred_fields_produce_approval_card_instead_of_immediate_registration(mocker):
    create_spy = mocker.patch.object(agent.notion, "create_task")
    client = _client_stub(mocker)
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "6001.001"
    key = agent._key(channel, thread_ts)
    mocker.patch.object(agent, "_invoke_structured", return_value=_ready_extraction())

    agent.handle_task_collection(client, channel, thread_ts, key, "U1")

    create_spy.assert_not_called()
    assert agent.STATE[key]["stage"] == "awaiting_approval"
    blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    action_ids = [el["action_id"] for b in blocks if b["type"] == "actions" for el in b["elements"]]
    assert "approve_task" in action_ids and "modify_task" in action_ids


def test_approval_card_shows_rationale_for_each_inferred_field():
    pending = {
        "task_name": "講師リストを作成する",
        "due_date": "2026-08-20",
        "priority": pure.PRIORITY_P1,
        "estimated_mins": 30,
        "scheduled_start": "2026-08-20T14:30:00+09:00",
    }
    inferred = {
        "due_date": "14:30開始+30分から推定",
        "estimated_mins": "30分経ったところで終了、から算出",
    }
    blocks = agent.build_approval_blocks(pending, inferred)
    body = "\n".join(b["text"]["text"] for b in blocks if b.get("type") == "section")

    assert "14:30開始+30分から推定" in body
    assert "30分経ったところで終了、から算出" in body
    assert "*タスク名:* 講師リストを作成する" in body
    # 推定した項目にのみ根拠が付く(推定していない項目には付かない)
    assert body.count("(推定:") == 2


def test_interpretation_change_is_surfaced_as_inferred_rationale():
    """項目6: 「22の19時にリマインドして」を稼働開始として解釈した場合、
    無言で確定せず根拠付きで提示される。"""
    pending = {
        "task_name": "レポート提出",
        "due_date": "2026-08-22",
        "priority": pure.PRIORITY_P1,
        "estimated_mins": 30,
        "scheduled_start": "2026-08-22T19:00:00+09:00",
    }
    inferred = {"scheduled_start": "「22の19時にリマインド」をリマインドではなく稼働開始時刻として解釈"}
    body = "\n".join(
        b["text"]["text"] for b in agent.build_approval_blocks(pending, inferred) if b.get("type") == "section"
    )
    assert "稼働開始時刻として解釈" in body
    assert "2026-08-22 19:00" in body


def test_approve_button_completes_registration_in_one_click(mocker):
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-approved")
    client = _client_stub(mocker)
    channel, thread_ts = "C1", "6002.001"
    key = agent._key(channel, thread_ts)
    future = datetime.now(TZ) + timedelta(hours=2)
    agent.STATE[key] = {
        "stage": "awaiting_approval",
        "pending_task": {
            "task_name": "t", "due_date": future.strftime("%Y-%m-%d"), "priority": pure.PRIORITY_P1,
            "estimated_mins": 30, "micro_action": None,
            "scheduled_start": future.isoformat(), "pm_feedback": "",
        },
        "inferred_fields": {"estimated_mins": "推定根拠"},
        "updated_at": agent._iso_now(),
        "expires_at": agent._awaiting_expires_at(),
    }
    body = {
        "actions": [{"value": "approve"}],
        "channel": {"id": channel},
        "message": {"ts": thread_ts, "thread_ts": thread_ts},
        "user": {"id": "U1"},
    }

    agent.on_approve_task(mocker.MagicMock(), body, client)

    create_spy.assert_called_once()
    assert agent.STATE[key]["stage"] == "active"


def test_approve_button_on_stale_approval_returns_visible_message(mocker):
    client = mocker.MagicMock()
    body = {
        "actions": [{"value": "approve"}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U1"},
    }
    agent.on_approve_task(mocker.MagicMock(), body, client)
    client.chat_postEphemeral.assert_called_once()


def test_modify_button_opens_modal_prefilled_with_inferred_values(mocker):
    client = mocker.MagicMock()
    channel, thread_ts = "C1", "6003.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_approval",
        "pending_task": {
            "task_name": "講師リスト作成", "due_date": "2026-09-01", "priority": pure.PRIORITY_P0,
            "estimated_mins": 45, "micro_action": "Excelを開く",
            "scheduled_start": "2026-09-01T14:30:00+09:00",
        },
        "inferred_fields": {"estimated_mins": "根拠"},
    }
    body = {
        "actions": [{"value": "modify"}],
        "channel": {"id": channel},
        "message": {"ts": thread_ts, "thread_ts": thread_ts},
        "user": {"id": "U1"},
        "trigger_id": "T999",
    }

    agent.on_modify_task(mocker.MagicMock(), body, client)

    view = client.views_open.call_args.kwargs["view"]
    by_id = {b["block_id"]: b for b in view["blocks"]}
    assert by_id[agent.MODAL_BLOCK_TASK_NAME]["element"]["initial_value"] == "講師リスト作成"
    assert by_id[agent.MODAL_BLOCK_ESTIMATED_MINS]["element"]["initial_value"] == "45"
    assert by_id[agent.MODAL_BLOCK_START_DATE]["element"]["initial_date"] == "2026-09-01"
    assert by_id[agent.MODAL_BLOCK_START_TIME]["element"]["initial_time"] == "14:30"
    metadata = json.loads(view["private_metadata"])
    assert metadata["channel"] == channel and metadata["thread_ts"] == thread_ts


def test_modified_modal_submission_returns_to_original_thread(mocker):
    """「修正する」から送信した場合、新しいスレッドを作らず元のスレッドへ登録する。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-modified")
    client = _client_stub(mocker)
    channel, thread_ts = "C1", "6008.001"
    metadata = json.dumps({"origin": "modify", "channel": channel, "thread_ts": thread_ts})
    future = datetime.now(TZ) + timedelta(hours=2)
    values = _modal_values(
        due_date=future.strftime("%Y-%m-%d"),
        start_date=future.strftime("%Y-%m-%d"), start_time=future.strftime("%H:%M"),
    )

    agent.on_task_modal_submit(
        mocker.MagicMock(), _submit_body(values, private_metadata=metadata), client
    )

    create_spy.assert_called_once()
    # アンカーメッセージ(新規スレッド作成)は投稿されない
    posted_texts = [c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list]
    assert not any("でタスクを登録しました" in t for t in posted_texts)
    assert all(c.kwargs.get("thread_ts") == thread_ts for c in client.chat_postMessage.call_args_list)


def test_no_inference_and_known_start_registers_without_asking(mocker):
    """推定が無く稼働開始も判明している場合は、往復ゼロで登録まで完了する。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-direct")
    client = _client_stub(mocker)
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "6004.001"
    key = agent._key(channel, thread_ts)
    future = datetime.now(TZ) + timedelta(hours=2)
    mocker.patch.object(
        agent, "_invoke_structured",
        return_value=_ready_extraction(
            inferred_fields={}, scheduled_start=future.isoformat(),
            due_date=future.strftime("%Y-%m-%d"),
        ),
    )

    agent.handle_task_collection(client, channel, thread_ts, key, "U1")

    create_spy.assert_called_once()
    assert agent.STATE[key]["stage"] == "active"


def test_p2_without_start_time_skips_start_time_phase(mocker):
    """P2は稼働開始が必須でないため、開始時刻の確認フェーズに入らず即登録する。"""
    create_spy = mocker.patch.object(agent.notion, "create_task", return_value="page-p2-direct")
    client = _client_stub(mocker)
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "6005.001"
    key = agent._key(channel, thread_ts)
    mocker.patch.object(
        agent, "_invoke_structured",
        return_value=_ready_extraction(priority=pure.PRIORITY_P2, inferred_fields={}, estimated_mins=15),
    )

    agent.handle_task_collection(client, channel, thread_ts, key, "U1")

    create_spy.assert_called_once()
    assert agent.STATE[key]["stage"] == "active"


def test_p0_without_start_time_still_asks_for_start_time(mocker):
    """P0/P1は稼働開始が必須のため、従来通り開始時刻の確定フェーズへ進む。"""
    create_spy = mocker.patch.object(agent.notion, "create_task")
    client = _client_stub(mocker)
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "6006.001"
    key = agent._key(channel, thread_ts)
    mocker.patch.object(
        agent, "_invoke_structured",
        return_value=_ready_extraction(priority=pure.PRIORITY_P0, micro_action="x", inferred_fields={}),
    )

    agent.handle_task_collection(client, channel, thread_ts, key, "U1")

    create_spy.assert_not_called()
    assert agent.STATE[key]["stage"] == "awaiting_start_time"


def test_cancel_escapes_awaiting_approval_stage(mocker):
    """承認待ちからも「取消」で脱出できる(Phase 1-Aの取消をawaiting_approvalにも適用)。"""
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "6007.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_approval",
        "pending_task": {"task_name": "t"},
        "expires_at": agent._awaiting_expires_at(),
    }
    client = _client_stub(mocker)
    event = {
        "client_msg_id": "ev-6007", "channel": channel, "ts": "6007.002",
        "thread_ts": thread_ts, "user": "U1", "text": "取消",
    }

    agent.on_message(event, client)

    assert agent.STATE.get(key, {}).get("stage") != "awaiting_approval"
