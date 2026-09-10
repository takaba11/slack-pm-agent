"""2026-08-30 の実機動作確認で見つかった不具合に対する回帰テスト。

観測された事象:
  F-1: 9日前のrunningタイマーが残り続け、以後すべての着手をWIP制限でブロックしていた
       (放置GCがIntervalTrigger(hours=24)のため、日次より短い再起動周期では一度も走らない)
  F-2: ブロック時の案内が、カードに実際に描画されているボタン名や場所と対応していなかった
  F-3: モーダルで確定させた稼働開始日時がタスクカードに表示されていなかった
  F-4: 「以下3点」と書きながら本文の列挙は2点、という不一致
  F-5: 自由文投稿の差し戻しに操作ボタンが無く、登録までの経路がテキスト往復だけだった
"""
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


# ---------------------------------------------------------------------------
# F-1: 放置タイマーが着手を永久にブロックしない
# ---------------------------------------------------------------------------

def test_abandoned_timer_is_reaped_on_demand_and_unblocks_start():
    """24時間を超えて放置されたrunningタイマーは、スケジューラを待たずに
    着手判定の中で中断され、WIP制限のロックが解除される。"""
    now = datetime(2026, 8, 30, 20, 18, tzinfo=TZ)
    agent.STATE["timers"] = {
        "stale": {
            "state": "running",
            "task_name": "9日前から進行中のタスク",
            "current_start": (now - timedelta(days=9)).isoformat(),
            "segments": [],
        }
    }

    assert agent._find_wip_conflict("new-page", now) is None
    assert agent.STATE["timers"]["stale"]["state"] == "abandoned"


def test_recent_running_timer_still_blocks_start():
    """放置ではない(閾値未満の)進行中タスクは、これまで通り着手をブロックする。"""
    now = datetime(2026, 8, 30, 20, 18, tzinfo=TZ)
    agent.STATE["timers"] = {
        "active": {
            "state": "running",
            "task_name": "本当に作業中のタスク",
            "current_start": (now - timedelta(minutes=30)).isoformat(),
            "segments": [],
        }
    }

    conflict = agent._find_wip_conflict("new-page", now)
    assert conflict is not None
    assert conflict["task_name"] == "本当に作業中のタスク"
    assert agent.STATE["timers"]["active"]["state"] == "running"


def test_paused_timer_is_also_reaped_after_threshold():
    now = datetime(2026, 8, 30, 20, 18, tzinfo=TZ)
    agent.STATE["timers"] = {
        "stale-paused": {
            "state": "paused",
            "task_name": "休憩したまま放置",
            "segments": [],
            "paused_at": (now - timedelta(days=3)).isoformat(),
        }
    }

    assert agent._find_wip_conflict("new-page", now) is None
    assert agent.STATE["timers"]["stale-paused"]["state"] == "abandoned"


# ---------------------------------------------------------------------------
# F-2: ブロック時の案内が、実在するボタン名と場所を指す
# ---------------------------------------------------------------------------

def test_wip_conflict_message_names_real_buttons_and_links_to_thread():
    message = agent._wip_conflict_message(
        {
            "page_id": "p1",
            "task_name": "進行中タスク",
            "elapsed_mins": 45,
            "channel": "C123",
            "thread_ts": "1788088326.134339",
            "state": "running",
        }
    )
    # runningのカードに実在するボタン名(完了/休憩)を案内している
    assert "完了" in message
    assert "休憩" in message
    # 進行中カードへ辿り着けるリンクがある
    assert "https://slack.com/archives/C123/p1788088326134339" in message


def test_wip_conflict_message_omits_pause_when_task_is_paused():
    """paused状態のカードには「休憩」ボタンが無いため、案内にも出さない。"""
    message = agent._wip_conflict_message(
        {"page_id": "p1", "task_name": "中断中のタスク", "elapsed_mins": 5, "state": "paused"}
    )
    assert "完了" in message
    assert "休憩" not in message


# ---------------------------------------------------------------------------
# F-3: カードに稼働開始日時が出る
# ---------------------------------------------------------------------------

def test_task_card_shows_scheduled_start():
    task = agent.TaskExtraction(
        is_ready=True,
        task_name="動作確認用のダミータスク",
        due_date="2026-08-31",
        priority="P1 (週内必須)",
        estimated_mins=30,
        micro_action=None,
        scheduled_start="2026-08-31T10:00:00+09:00",
        pm_response="",
    )
    rendered = str(agent.build_task_card("page-1", task))
    assert "稼働開始" in rendered
    assert "2026-08-31 10:00" in rendered


def test_task_card_shows_placeholder_when_scheduled_start_missing():
    task = agent.TaskExtraction(
        is_ready=True,
        task_name="開始未設定",
        due_date="2026-08-31",
        priority="P2 (余力があれば)",
        estimated_mins=30,
        pm_response="",
    )
    rendered = str(agent.build_task_card("page-2", task))
    assert "稼働開始" in rendered
    assert "未設定" in rendered


def test_task_snapshot_from_notion_data_carries_scheduled_start():
    snapshot = agent._task_snapshot_from_data(
        {
            "task_name": "T",
            "due_date": "2026-08-31",
            "priority": "P1 (週内必須)",
            "estimated_mins": 30,
            "micro_action": "",
            "scheduled_start": "2026-08-31T10:00:00+09:00",
        }
    )
    assert snapshot.scheduled_start == "2026-08-31T10:00:00+09:00"


# ---------------------------------------------------------------------------
# F-4: 「以下N点」は本文の列挙数に一致させる
# ---------------------------------------------------------------------------

def test_count_phrase_follows_actual_enumeration_in_body():
    text = "以下3点を即時回答してください。\n① 優先度\n- P0（当日必須）\n② タスク名（完了定義）\n具体的に書いてください。"
    # missing_or_vague_fields が3件でも、本文の列挙が2点なら2点に合わせる
    corrected = pure.correct_count_phrase(text, 3)
    assert "以下2点" in corrected
    assert "以下3点" not in corrected


def test_count_phrase_falls_back_to_list_length_without_enumeration():
    """本文に列挙が無い場合は、これまで通り呼び出し元の件数にフォールバックする。"""
    assert pure.correct_count_phrase("以下2点を今すぐ回答してください。", 3) == "以下3点を今すぐ回答してください。"


def test_count_enumerated_items_supports_common_bullet_styles():
    assert pure.count_enumerated_items("① あ\n② い\n③ う") == 3
    assert pure.count_enumerated_items("1. あ\n2. い") == 2
    assert pure.count_enumerated_items("(1) あ\n(2) い\n(3) う") == 3
    assert pure.count_enumerated_items("- あ\n- い") == 0


# ---------------------------------------------------------------------------
# F-5: 差し戻し時もボタン1つでフォーム入力に進める
# ---------------------------------------------------------------------------

def test_clarification_message_offers_modal_button_and_keeps_partial_values(mocker):
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "5001.001"
    key = agent._key(channel, thread_ts)
    client = _client_stub(mocker)
    result = agent.TaskExtraction(
        is_ready=False,
        task_name=None,
        due_date="2026-08-31",
        priority=None,
        estimated_mins=60,
        scheduled_start="2026-08-31T15:00:00+09:00",
        missing_or_vague_fields=["priority", "task_name"],
        pm_response="以下2点を即時回答してください。\n① 優先度\n② タスク名",
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=result)

    event = {
        "client_msg_id": "ev-5001", "channel": channel, "ts": "5001.002",
        "thread_ts": thread_ts, "user": "U1", "text": "明日の15時から資料整理を1時間やる",
    }
    agent.on_message(event, client)

    blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    action_ids = [
        element.get("action_id")
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
    ]
    assert "open_task_modal" in action_ids, "差し戻し時にフォームへ進むボタンが無い"

    # 推定済みの値はモーダルの初期値として引き継がれる
    partial = agent.STATE[key]["partial_task"]
    assert partial["due_date"] == "2026-08-31"
    assert partial["estimated_mins"] == 60
    prefill = agent._pending_task_to_modal_prefill(partial)
    assert prefill["start_date"] == "2026-08-31"
    assert prefill["start_time"] == "15:00"


def test_open_task_modal_handler_is_registered():
    registered = {name for kind, name, _ in agent._HANDLER_REGISTRATIONS if kind == "action"}
    assert "open_task_modal" in registered


# ---------------------------------------------------------------------------
# F-6: 未着手カードからも完了報告に到達できる
# ---------------------------------------------------------------------------

def _action_ids(timer_state):
    return [e["action_id"] for e in agent._card_action_elements("page-x", timer_state)]


def test_unstarted_card_offers_complete_button():
    """着手前でも「完了」を押せる。着手がWIP制限で塞がれている状況でも、
    完了報告(実績入力モーダル)に到達できる必要がある。"""
    assert "complete_task" in _action_ids(None)
    assert "start_task" in _action_ids(None)


def test_abandoned_card_offers_complete_button():
    assert "complete_task" in _action_ids("abandoned")


def test_done_card_still_has_no_buttons():
    assert _action_ids("done") == []


def test_complete_transition_is_allowed_without_timer():
    """描画だけでなく遷移検証側も未計測の完了を許可していることを固定する。"""
    assert pure._validate_transition("complete_task", "Ready", None) is None


def test_complete_is_still_rejected_after_done():
    """Doneは恒久的な終端。完了の許可範囲を広げても、そこは変えない。"""
    assert pure._validate_transition("complete_task", pure.STATUS_DONE, None) is not None
    assert pure._validate_transition("complete_task", pure.STATUS_IN_PROGRESS, "done") is not None
