from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent

TZ = ZoneInfo("Asia/Tokyo")


def test_classify_queueable_codes():
    for code in ["rate_limited", "internal_server_error", "service_unavailable", "bad_gateway", "gateway_timeout"]:
        err = agent.NotionTaskError("x", code=code)
        assert agent._classify_notion_error(err) == "queue"


def test_classify_validation_error_not_queued():
    err = agent.NotionTaskError("x", code="validation_error")
    assert agent._classify_notion_error(err) == "validation"


def test_classify_unauthorized_is_auth():
    err = agent.NotionTaskError("x", code="unauthorized")
    assert agent._classify_notion_error(err) == "auth"


def test_classify_object_not_found():
    err = agent.NotionTaskError("x", code="object_not_found")
    assert agent._classify_notion_error(err) == "not_found"


def test_classify_unknown_code_defaults_to_validation():
    """未知のコードはホワイトリスト方式でキューに積まない側に倒す。"""
    err = agent.NotionTaskError("x", code="some_future_code_we_dont_know")
    assert agent._classify_notion_error(err) == "validation"


def test_classify_none_code_defaults_to_validation():
    err = agent.NotionTaskError("x")
    assert agent._classify_notion_error(err) == "validation"


def test_write_or_queue_returns_result_on_success():
    assert agent._write_or_queue("update_status", {"page_id": "p1"}, "C1", "1", lambda: "ok") == "ok"
    assert agent.STATE.get("pending_writes", {}) == {}


def test_write_or_queue_queues_retryable_error_and_returns_sentinel():
    def fail():
        raise agent.NotionTaskError("down", code="service_unavailable")

    result = agent._write_or_queue("update_status", {"page_id": "p1", "status": "Done"}, "C1", "1", fail)
    assert result is agent._QUEUED
    assert "update_status:p1" in agent.STATE.get("pending_writes", {})


def test_write_or_queue_reraises_non_queueable_error():
    def fail():
        raise agent.NotionTaskError("bad", code="validation_error")

    try:
        agent._write_or_queue("update_status", {"page_id": "p1"}, "C1", "1", fail)
        assert False, "should have raised"
    except agent.NotionTaskError:
        pass
    assert agent.STATE.get("pending_writes", {}) == {}


def test_create_task_dedup_key_collapses_duplicate_queue_attempts():
    """C-4-c: 同一スレッドからcreate_taskを2回キューに積んでも1件しか残らない。"""
    err = agent.NotionTaskError("down", code="service_unavailable")
    agent._enqueue_pending_write(
        "create_task", {"task_name": "初回", "channel": "C1", "thread_ts": "999"}, "C1", "999", err
    )
    agent._enqueue_pending_write(
        "create_task", {"task_name": "再試行後の値", "channel": "C1", "thread_ts": "999"}, "C1", "999", err
    )
    pending = agent.STATE.get("pending_writes", {})
    assert len(pending) == 1
    assert list(pending.values())[0]["payload"]["task_name"] == "再試行後の値"


def test_update_status_dedup_key_is_per_page():
    err = agent.NotionTaskError("down", code="service_unavailable")
    agent._enqueue_pending_write("update_status", {"page_id": "pX", "status": "Done"}, "C1", "1", err)
    agent._enqueue_pending_write("update_status", {"page_id": "pY", "status": "Done"}, "C1", "1", err)
    pending = agent.STATE.get("pending_writes", {})
    assert set(pending.keys()) == {"update_status:pX", "update_status:pY"}


def test_schedule_conflict_includes_pending_queue_tasks(mocker):
    """C-4-b: Notionに未反映のキュー内タスクとも衝突判定を行う。"""
    mocker.patch.object(agent.notion, "get_scheduled_tasks", return_value=[])
    agent.STATE["pending_writes"] = {
        "create_task:C1:888": {
            "op": "create_task",
            "payload": {
                "task_name": "キュー内タスク",
                "scheduled_start": datetime(2026, 8, 20, 14, 0, tzinfo=TZ).isoformat(),
                "estimated_mins": 60,
            },
        }
    }
    overlap_start = datetime(2026, 8, 20, 14, 30, tzinfo=TZ)
    conflict = agent._find_schedule_conflict(overlap_start, 30)
    assert conflict is not None
    assert conflict["task_name"] == "キュー内タスク"


def test_schedule_conflict_boundary_touch_is_not_a_conflict(mocker):
    mocker.patch.object(
        agent.notion,
        "get_scheduled_tasks",
        return_value=[
            {
                "task_name": "既存タスク",
                "scheduled_start": datetime(2026, 8, 20, 14, 0, tzinfo=TZ).isoformat(),
                "estimated_mins": "60",
            }
        ],
    )
    boundary_start = datetime(2026, 8, 20, 15, 0, tzinfo=TZ)  # 既存タスクの終了時刻と完全一致
    assert agent._find_schedule_conflict(boundary_start, 30) is None


def test_block_task_returns_false_when_already_blocked(mocker):
    import scheduler as standup_scheduler

    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_BLOCKED})
    result = standup_scheduler.block_task(agent.notion, mock_client, "C_ALERTS", "p1", "reason")
    assert result is False
    mock_client.chat_postMessage.assert_not_called()


def test_block_task_blocks_and_alerts_when_not_yet_blocked(mocker):
    import scheduler as standup_scheduler

    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_IN_PROGRESS})
    update_status_spy = mocker.patch.object(agent.notion, "update_status")
    result = standup_scheduler.block_task(agent.notion, mock_client, "C_ALERTS", "p2", "reason", "タスク名")
    assert result is True
    update_status_spy.assert_called_once_with("p2", agent.STATUS_BLOCKED)
    mock_client.chat_postMessage.assert_called_once()


def test_flush_pending_writes_success_notifies_thread(mocker):
    """Notion書き込み失敗→pending_writesに積まれる→フラッシュジョブで復旧→スレッド通知、を確認する。"""
    mock_client = mocker.MagicMock()
    past = (datetime.now(TZ) - timedelta(minutes=1)).isoformat()
    agent.STATE["pending_writes"] = {
        "update_status:p1": {
            "op": "update_status",
            "payload": {"page_id": "p1", "status": agent.STATUS_DONE},
            "channel": "C1",
            "thread_ts": "111",
            "attempts": 1,
            "last_error": "service_unavailable",
            "created_at": past,
            "next_retry_at": past,
        }
    }
    mocker.patch.object(agent.notion, "update_status", return_value=None)
    agent._flush_pending_writes(mock_client)
    assert "update_status:p1" not in agent.STATE.get("pending_writes", {})
    mock_client.chat_postMessage.assert_called_once()
    assert "復旧しました" in mock_client.chat_postMessage.call_args.kwargs["text"]


def test_flush_pending_writes_not_yet_due_is_skipped(mocker):
    mock_client = mocker.MagicMock()
    future = (datetime.now(TZ) + timedelta(minutes=30)).isoformat()
    agent.STATE["pending_writes"] = {
        "update_status:p2": {
            "op": "update_status",
            "payload": {"page_id": "p2", "status": agent.STATUS_DONE},
            "channel": "C1",
            "thread_ts": "222",
            "attempts": 1,
            "last_error": "service_unavailable",
            "created_at": datetime.now(TZ).isoformat(),
            "next_retry_at": future,
        }
    }
    agent._flush_pending_writes(mock_client)
    assert "update_status:p2" in agent.STATE.get("pending_writes", {})
    mock_client.chat_postMessage.assert_not_called()


def test_decomposition_mode_triggers_after_three_rejections(mocker):
    """2-10: 差し戻し3回で分解モードに切り替わり、clarify_countがリセットされる。"""
    channel, thread_ts = "C1", "999"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "collecting", "clarify_count": 3}

    mock_client = mocker.MagicMock()
    mock_client.conversations_replies.return_value = {"messages": []}
    mock_client.auth_test.return_value = {"user_id": "UBOT"}

    decomposition = agent.TaskDecomposition(
        is_too_large=True, subtasks=["最初のサブタスク", "次のサブタスク"], pm_response="粒度が大きすぎます。分解しました。"
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=decomposition)

    agent.handle_task_collection(mock_client, channel, thread_ts, key, "U123")

    mock_client.chat_postMessage.assert_called_once()
    assert agent.STATE[key]["clarify_count"] == 0
    assert agent.STATE[key]["stage"] == "collecting"


def test_idempotent_event_cache_persists_across_simulated_restart():
    """C-6: インメモリLRUをクリアしても、永続化されたprocessed_eventsが二重登録を防ぐ。"""
    event_id = "Ev999.unique"
    assert agent._is_duplicate_event(event_id) is False
    assert event_id in agent.STATE.get("processed_events", {})

    # プロセス再起動を模擬: インメモリキャッシュのみクリア
    agent._SEEN_EVENT_IDS.clear()
    assert agent._is_duplicate_event(event_id) is True
