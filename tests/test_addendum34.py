"""追補3(N-1..N-9)・追補4(R-1..R-13)で新規実装した項目のテスト。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import agent
import notion_task_client as ntc
import pure

TZ = ZoneInfo("Asia/Tokyo")


# ---- R-2 / N-2: PM Feedback分割・上限トリム ------------------------------

def test_rich_text_chunks_long_strings():
    long_text = "あ" * 4500
    result = pure._rich_text(long_text)
    chunks = result["rich_text"]
    assert len(chunks) == 3
    assert all(len(c["text"]["content"]) <= 2000 for c in chunks)
    assert "".join(c["text"]["content"] for c in chunks) == long_text


def test_rich_text_empty_string_still_produces_one_element():
    result = pure._rich_text(None)
    assert result["rich_text"] == [{"text": {"content": ""}}]


def test_trim_pm_feedback_keeps_newest_drops_oldest():
    entries = [f"[2026-08-{d:02d} 09:00] entry number {d}" for d in range(1, 21)]
    combined = "\n".join(entries)
    assert len(combined) > 200
    trimmed = pure._trim_pm_feedback(combined, max_chars=200)
    assert len(trimmed) <= 200 or trimmed == pure._PM_FEEDBACK_TRUNCATION_NOTICE
    # 最新のエントリ(entry number 20)は残り、最古(entry number 1)は消えている
    assert "entry number 20" in trimmed
    assert "entry number 1]" not in trimmed and "entry number 1\n" not in trimmed and not trimmed.endswith("entry number 1")
    assert pure._PM_FEEDBACK_TRUNCATION_NOTICE in trimmed


def test_trim_pm_feedback_no_trim_when_under_limit():
    text = "[2026-08-20 09:00] short"
    assert pure._trim_pm_feedback(text, max_chars=8000) == text


def test_trim_pm_feedback_single_oversized_entry_keeps_tail_not_wiped():
    """レビューで発見されたバグの回帰テスト: 単一エントリがmax_chars超過だと、
    削除ループがentriesを空にしてしまい、通知文だけが残って過去分も含め全消しに
    なっていた。全消しにせず、そのエントリの末尾(=最新情報)をmax_charsに収まる
    だけ残すこと。"""
    huge_entry = "[2026-08-20 09:00] " + ("x" * 9000)
    assert len(huge_entry) == 9019
    trimmed = pure._trim_pm_feedback(huge_entry, max_chars=8000)
    assert trimmed != pure._PM_FEEDBACK_TRUNCATION_NOTICE
    assert len(trimmed) <= 8000
    assert trimmed.startswith(pure._PM_FEEDBACK_TRUNCATION_NOTICE)
    # 末尾(最新側)の内容が残っている
    assert trimmed.endswith("x" * 100)


def test_trim_pm_feedback_does_not_cut_mid_entry():
    entries = [f"[2026-08-{d:02d} 09:00] " + ("x" * 50) for d in range(1, 6)]
    combined = "\n".join(entries)
    trimmed = pure._trim_pm_feedback(combined, max_chars=120)
    # 残っているエントリは必ず"[YYYY-MM-DD HH:MM] "で始まる(行の途中で切れていない)
    for line in trimmed.split("\n"):
        if line == pure._PM_FEEDBACK_TRUNCATION_NOTICE or not line:
            continue
        assert line.startswith("[2026-08-")


# ---- R-3: 完了済みスレッドへの再投稿で二重登録されない ----------------------

def test_on_complete_uses_tombstone_not_pop(mocker):
    """on_complete後、STATEエントリはpopされず`completed`ステージのtombstoneになる。"""
    channel, thread_ts = "C1", "999"
    key = agent._key(channel, thread_ts)
    page_id = "p-complete-test"

    agent.STATE[key] = {"stage": "active", "page_id": page_id}
    agent.STATE.setdefault("timers", {})[page_id] = {
        "state": "running",
        "channel": channel,
        "thread_ts": thread_ts,
        "message_ts": "111.222",
        "task_name": "テスト",
        "current_start": datetime.now(TZ).isoformat(),
        "segments": [],
    }
    mocker.patch.object(agent.notion, "update_status", return_value=None)
    mocker.patch.object(agent.notion, "record_completion", return_value=None)
    mocker.patch.object(
        agent.notion,
        "get_task",
        return_value={"status": agent.STATUS_IN_PROGRESS, "estimated_mins": "30", "slack_user": ""},
    )

    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": channel},
        "message": {"ts": "111.222", "thread_ts": thread_ts},
        "user": {"id": "U1"},
    }
    ack = mocker.MagicMock()
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "111.222"}

    agent.on_complete(ack, body, client)

    assert agent.STATE[key]["stage"] == "completed"
    assert agent.STATE[key]["page_id"] == page_id


def test_completed_stage_does_not_trigger_task_collection(mocker):
    """R-3: completedステージのスレッドに投稿しても、handle_task_collectionは呼ばれない
    (=二重登録されない)。"""
    channel, thread_ts = "C1", "888"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "completed", "page_id": "p1", "updated_at": agent._iso_now()}

    collection_spy = mocker.patch.object(agent, "handle_task_collection")
    client = mocker.MagicMock()
    event = {
        "client_msg_id": "ev-completed-1",
        "channel": channel,
        "ts": "888.001",
        "thread_ts": thread_ts,
        "user": "U1",
        "text": "ありがとうございます",
    }
    agent.on_message(event, client)
    collection_spy.assert_not_called()


# ---- R-4: done/abandonedタイマーのGC ------------------------------------

def test_gc_stale_timers_removes_old_done_entries():
    old_updated = (datetime.now(TZ) - timedelta(days=10)).isoformat()
    recent_updated = datetime.now(TZ).isoformat()
    agent.STATE["timers"] = {
        "old-done": {"state": "done", "updated_at": old_updated},
        "recent-done": {"state": "done", "updated_at": recent_updated},
        "old-running": {"state": "running", "updated_at": old_updated},
    }
    agent._gc_stale_timers()
    remaining = agent.STATE["timers"]
    assert "old-done" not in remaining
    assert "recent-done" in remaining
    assert "old-running" in remaining  # runningは対象外


def test_gc_stale_reminders_removes_old_entries():
    old_run_at = (datetime.now(TZ) - timedelta(days=40)).isoformat()
    recent_run_at = datetime.now(TZ).isoformat()
    agent.STATE["reminders"] = {
        "old": {"run_at": old_run_at, "page_id": "p1"},
        "recent": {"run_at": recent_run_at, "page_id": "p2"},
    }
    agent._gc_stale_reminders()
    remaining = agent.STATE["reminders"]
    assert "old" not in remaining
    assert "recent" in remaining


# ---- レビュー指摘: _guard_button の戻り値判定は `is None` で統一すること ------
# (Statusが空文字列のとき `not ""` が真になり、`if not _guard_button(...)` の
# 呼び出し側5箇所が黙って早期returnしていた。on_startだけ `is None` で正しかった)

def test_guard_button_returns_empty_string_not_none_when_status_blank(mocker):
    page_id = "p-blank-status"
    agent.STATE["timers"] = {page_id: {"state": "running", "owner_user_id": "U1"}}
    mocker.patch.object(agent.notion, "get_task", return_value={"status": "", "slack_user": ""})
    client = mocker.MagicMock()
    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U1"},
    }
    result = agent._guard_button(client, body, page_id, "C1", "1.1", "pause_task")
    assert result == ""
    assert result is not None


def test_on_pause_proceeds_when_notion_status_is_blank(mocker):
    """空文字列ステータスでも `is None` 判定なら休憩ボタンが正常に動作する
    (`not ""` による黙った早期returnの回帰防止)。"""
    page_id = "p-blank-status-2"
    now = datetime.now(TZ)
    agent.STATE["timers"] = {
        page_id: {
            "state": "running",
            "owner_user_id": "U1",
            "channel": "C1",
            "thread_ts": "1.1",
            "message_ts": "1.1",
            "task_name": "T",
            "current_start": now.isoformat(),
            "segments": [],
        }
    }
    mocker.patch.object(agent.notion, "get_task", return_value={"status": "", "slack_user": "U1"})
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}
    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U1"},
    }
    ack = mocker.MagicMock()
    agent.on_pause(ack, body, client)
    client.chat_postMessage.assert_called_once()
    assert agent.STATE["timers"][page_id]["state"] == "paused"


# ---- R-6: 所有者検証はNotionの Slack User を正とする ------------------------

def test_guard_button_uses_notion_slack_user_as_source_of_truth(mocker):
    """timersにエントリが無くても、Notion側のSlack Userが別人ならブロックする。"""
    page_id = "p-owner-test"
    mocker.patch.object(
        agent.notion,
        "get_task",
        return_value={"status": agent.STATUS_READY, "slack_user": "U_OWNER"},
    )
    client = mocker.MagicMock()
    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U_STRANGER"},
    }
    result = agent._guard_button(client, body, page_id, "C1", "1.1", "start_task")
    assert result is None
    client.chat_postEphemeral.assert_called_once()


def test_guard_button_allows_when_no_owner_info_anywhere(mocker):
    """Notionにもtimersにも所有者情報が無い(新プロパティ追加前のタスク等)場合は許可する。"""
    page_id = "p-legacy-test"
    mocker.patch.object(
        agent.notion, "get_task", return_value={"status": agent.STATUS_READY, "slack_user": ""}
    )
    client = mocker.MagicMock()
    body = {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.1", "thread_ts": "1.1"},
        "user": {"id": "U_ANYONE"},
    }
    result = agent._guard_button(client, body, page_id, "C1", "1.1", "start_task")
    assert result == agent.STATUS_READY


# ---- R-7: WIP判定の候補がNotion上ではDoneだった場合の補正 -------------------

def test_find_wip_conflict_corrects_stale_done_timer(mocker):
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "stale-done-in-notion": {
            "state": "running",
            "task_name": "実はNotion上ではDone",
            "current_start": now.isoformat(),
            "segments": [],
        }
    }
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_DONE})
    conflict = agent._find_wip_conflict("other-page", now)
    assert conflict is None
    assert agent.STATE["timers"]["stale-done-in-notion"]["state"] == "done"


def test_find_wip_conflict_still_blocks_when_genuinely_running(mocker):
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "really-running": {
            "state": "running",
            "task_name": "本当に進行中",
            "current_start": now.isoformat(),
            "segments": [],
        }
    }
    mocker.patch.object(agent.notion, "get_task", return_value={"status": agent.STATUS_IN_PROGRESS})
    conflict = agent._find_wip_conflict("other-page", now)
    assert conflict is not None
    assert conflict["task_name"] == "本当に進行中"


# ---- N-4: Notion書き込みの直列化ロック ------------------------------------

def test_notion_task_client_has_write_lock():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    assert hasattr(client, "_write_lock")
    # ロックが実際に取得・解放できること
    acquired = client._write_lock.acquire(timeout=1)
    assert acquired
    client._write_lock.release()


# ---- N-5: create_taskの二段階コミット(冪等性) -----------------------------

def test_flush_pending_writes_skips_recreate_when_checkpointed(mocker):
    """create_page済み(created_page_id記録済み)のpending_writeは、Notionへ再度
    create_taskを呼ばずに成功処理へ進む。"""
    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    agent.STATE["pending_writes"] = {
        "create_task:C1:777": {
            "op": "create_task",
            "payload": {
                "task_name": "冪等性テスト",
                "due_date": "2026-08-25",
                "priority": agent.PRIORITY_P1 if hasattr(agent, "PRIORITY_P1") else "P1 (週内必須)",
                "estimated_mins": 30,
                "micro_action": "x",
            },
            "channel": "C1",
            "thread_ts": "777",
            "attempts": 1,
            "created_at": past,
            "next_retry_at": past,
            "created_page_id": "already-created-page-id",
        }
    }
    create_task_spy = mocker.patch.object(agent.notion, "create_task")
    mock_client = mocker.MagicMock()
    mock_client.chat_postMessage.return_value = {"ts": "1.1"}
    agent._flush_pending_writes(mock_client)
    create_task_spy.assert_not_called()
    assert "create_task:C1:777" not in agent.STATE.get("pending_writes", {})


# ---- N-7: due_date必須化 --------------------------------------------------

def test_create_task_raises_without_due_date():
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    with pytest.raises(ntc.NotionTaskError):
        client.create_task(
            task_name="テスト",
            due_date=None,
            priority="P1 (週内必須)",
            estimated_mins=30,
            micro_action="x",
        )


# ---- N-8: 40件上限で強制分解モード -----------------------------------------

def test_history_over_40_messages_forces_decomposition(mocker):
    channel, thread_ts = "C1", "666"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "collecting", "clarify_count": 0}

    many_messages = [{"user": "U1", "text": f"message {i}"} for i in range(50)]
    client = mocker.MagicMock()
    client.conversations_replies.return_value = {"messages": many_messages, "has_more": False}
    client.auth_test.return_value = {"user_id": "UBOT"}

    decomposition = agent.TaskDecomposition(is_too_large=True, subtasks=["a", "b"], pm_response="分解しました")
    mocker.patch.object(agent, "_invoke_structured", return_value=decomposition)

    agent.handle_task_collection(client, channel, thread_ts, key, "U1")

    client.chat_postMessage.assert_called_once()
    assert agent.STATE[key]["clarify_count"] == 0
