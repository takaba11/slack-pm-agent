from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from freezegun import freeze_time

import agent

TZ = ZoneInfo("Asia/Tokyo")


def test_reminder_skipped_when_already_in_progress(mocker):
    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_IN_PROGRESS})
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["reminders"] = {}
    agent._process_reminder_entry(
        mock_client,
        "reminder:p1",
        {
            "kind": "start_reminder",
            "page_id": "p1",
            "channel": "C1",
            "thread_ts": "111",
            "task_name": "T",
            "micro_action": "M",
            "run_at": now.isoformat(),
        },
        now,
    )
    mock_client.chat_postMessage.assert_not_called()
    assert "reminder:p1" not in agent.STATE.get("reminders", {})


def test_reminder_fires_and_schedules_chase_jobs(mocker):
    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_READY})
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["reminders"] = {}
    agent._process_reminder_entry(
        mock_client,
        "reminder:p2",
        {
            "kind": "start_reminder",
            "page_id": "p2",
            "channel": "C1",
            "thread_ts": "222",
            "task_name": "T2",
            "micro_action": "M2",
            "run_at": now.isoformat(),
        },
        now,
    )
    mock_client.chat_postMessage.assert_called_once()
    reminders = agent.STATE.get("reminders", {})
    assert "reminder:p2_chase15" in reminders
    assert "reminder:p2_chase30" in reminders
    assert reminders["reminder:p2_chase15"]["run_at"] == (now + timedelta(minutes=15)).isoformat()
    assert reminders["reminder:p2_chase30"]["run_at"] == (now + timedelta(minutes=30)).isoformat()


def test_chase30_blocks_task_and_alerts_once(mocker):
    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_READY})
    mocker.patch.object(agent.notion, "update_status")
    now = datetime(2026, 8, 20, 10, 30, tzinfo=TZ)
    agent.STATE["reminders"] = {}
    agent._process_reminder_entry(
        mock_client,
        "reminder:p3_chase30",
        {
            "kind": "chase30",
            "page_id": "p3",
            "channel": "C1",
            "thread_ts": "333",
            "task_name": "T3",
            "run_at": now.isoformat(),
        },
        now,
    )
    agent.notion.update_status.assert_called_once_with("p3", agent.STATUS_BLOCKED)
    # スレッドへの通知 + #alerts への通知の2回
    assert mock_client.chat_postMessage.call_count == 2


def test_startup_sweep_posts_delayed_notice_for_past_reminder(mocker):
    """再起動時の復元: run_atが既に過去のリマインドは、起動直後に遅延通知として処理される。"""
    mock_client = mocker.MagicMock()
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_READY})

    past_run_at = datetime(2026, 8, 20, 8, 0, tzinfo=TZ)
    agent.STATE["reminders"] = {
        "reminder:p4": {
            "kind": "start_reminder",
            "page_id": "p4",
            "channel": "C1",
            "thread_ts": "444",
            "task_name": "T4",
            "micro_action": "M4",
            "run_at": past_run_at.isoformat(),
        }
    }

    with freeze_time(datetime(2026, 8, 20, 9, 0, tzinfo=TZ)):
        agent._run_startup_reminder_sweep(mock_client)

    mock_client.chat_postMessage.assert_called_once()
    sent_text = mock_client.chat_postMessage.call_args.kwargs["text"]
    assert "過ぎています" in sent_text
    assert "reminder:p4" not in agent.STATE.get("reminders", {})


def test_startup_sweep_ignores_future_reminder(mocker):
    mock_client = mocker.MagicMock()
    future_run_at = datetime(2026, 8, 21, 9, 0, tzinfo=TZ)
    agent.STATE["reminders"] = {
        "reminder:p5": {
            "kind": "start_reminder",
            "page_id": "p5",
            "channel": "C1",
            "thread_ts": "555",
            "task_name": "T5",
            "micro_action": "M5",
            "run_at": future_run_at.isoformat(),
        }
    }
    with freeze_time(datetime(2026, 8, 20, 9, 0, tzinfo=TZ)):
        agent._run_startup_reminder_sweep(mock_client)

    mock_client.chat_postMessage.assert_not_called()
    assert "reminder:p5" in agent.STATE.get("reminders", {})


def test_pending_page_id_reminder_skips_notion_check_and_notes_pending(mocker):
    """C-4-a: create_taskがpending_writes中(page_id未確定)でもリマインドは発火し、
    文面に保留中である旨が付記される。Notionのステータス確認は行わない。"""
    mock_client = mocker.MagicMock()
    get_task_spy = mocker.patch.object(agent.notion, "get_task")
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["reminders"] = {}
    agent._process_reminder_entry(
        mock_client,
        "reminder:pending:C1:999",
        {
            "kind": "start_reminder",
            "page_id": None,
            "channel": "C1",
            "thread_ts": "999",
            "task_name": "保留タスク",
            "micro_action": "M",
            "run_at": now.isoformat(),
        },
        now,
    )
    get_task_spy.assert_not_called()
    mock_client.chat_postMessage.assert_called_once()
    assert "保留中" in mock_client.chat_postMessage.call_args.kwargs["text"]


def test_cancel_task_jobs_removes_only_matching_page(mocker):
    agent.STATE["reminders"] = {
        "reminder:pA": {"page_id": "pA", "kind": "start_reminder"},
        "reminder:pA_chase15": {"page_id": "pA", "kind": "chase15"},
        "reminder:pB": {"page_id": "pB", "kind": "start_reminder"},
    }
    agent.cancel_task_jobs("pA")
    remaining = agent.STATE.get("reminders", {})
    assert set(remaining.keys()) == {"reminder:pB"}


def test_backfill_reminder_page_id_updates_base_and_chase_jobs():
    agent.STATE["reminders"] = {
        "reminder:pending:C1:1": {"page_id": None, "kind": "start_reminder"},
        "reminder:pending:C1:1_chase15": {"page_id": None, "kind": "chase15"},
        "reminder:pending:C1:1_chase30": {"page_id": None, "kind": "chase30"},
    }
    agent._backfill_reminder_page_id("reminder:pending:C1:1", "real-page")
    reminders = agent.STATE["reminders"]
    assert all(r["page_id"] == "real-page" for r in reminders.values())
