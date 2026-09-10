"""G-11: WIP制限が TOCTOU で、同時進行が2件通る。

`_find_wip_conflict` はロック内でスナップショットを取ってすぐ解放し、その後
`notion.get_task` を挟み、`on_start` が改めてロックを取って `_timer_start` する。
check と act の間でロックが途切れているため、`MAX_CONCURRENT_TASKS=1` でも
カードA・カードBの[着手]を同じ秒に押す(またはG-10でackを落としたSlackの再送で)
両方のBoltスレッドが「runningなし」を見て両方通り、runningタイマーが2本になる。
以後の衝突メッセージは列挙順で決まる任意の1件を指すようになる。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import agent

TZ = ZoneInfo("Asia/Tokyo")


def _button_body(page_id, thread_ts):
    return {
        "actions": [{"value": page_id}],
        "channel": {"id": "C1"},
        "message": {"ts": thread_ts, "thread_ts": thread_ts},
        "user": {"id": "U1"},
        "trigger_id": "T1",
    }


def _running_timers():
    return [
        pid for pid, e in agent.STATE.get("timers", {}).items()
        if e.get("state") in ("running", "paused")
    ]


# ---------------------------------------------------------------------------
# 着手の確保(claim)が不可分であること
# ---------------------------------------------------------------------------

def test_claim_is_rejected_when_another_task_is_already_running():
    now = datetime.now(TZ)
    agent.STATE["timers"] = {
        "other": {"state": "running", "task_name": "進行中", "current_start": now.isoformat(), "segments": []},
    }

    claimed, _previous, conflict = agent._claim_wip_slot("mine", now)

    assert claimed is False
    assert conflict is not None and conflict["page_id"] == "other"
    assert "mine" not in _running_timers()


def test_second_claim_fails_after_first_succeeds():
    """同一ロック区間でcheck-and-actするため、2件目は必ず弾かれる。"""
    now = datetime.now(TZ)
    agent.STATE["timers"] = {}

    first, _prev1, conflict1 = agent._claim_wip_slot("A", now)
    second, _prev2, conflict2 = agent._claim_wip_slot("B", now)

    assert first is True and conflict1 is None
    assert second is False and conflict2 is not None
    assert _running_timers() == ["A"]


def test_claim_can_be_released_restoring_previous_state():
    """Notion書き込みが失敗/キュー投入されたら確保を戻す(ローカルのみなので安全)。"""
    now = datetime.now(TZ)
    agent.STATE["timers"] = {
        "A": {"state": "abandoned", "task_name": "再着手", "segments": [{"start": "x", "end": "y"}]},
    }

    claimed, previous, _ = agent._claim_wip_slot("A", now)
    assert claimed is True
    assert agent.STATE["timers"]["A"]["state"] == "running"

    agent._release_wip_claim("A", previous)

    assert agent.STATE["timers"]["A"]["state"] == "abandoned"
    assert agent.STATE["timers"]["A"]["segments"] == [{"start": "x", "end": "y"}]


# ---------------------------------------------------------------------------
# on_start 経由の統合確認
# ---------------------------------------------------------------------------

def test_concurrent_start_presses_do_not_produce_two_running_timers(mocker):
    """Notion書き込み中に別スレッドの[着手]が割り込んでも、runningは1本に留まる。"""
    agent.STATE["timers"] = {}
    agent.MAX_CONCURRENT_TASKS = 1

    mocker.patch.object(
        agent.notion, "get_task",
        return_value={"status": agent.STATUS_READY, "slack_user": "U1", "task_name": "t",
                      "due_date": "2026-09-30", "priority": "P1 (週内必須)",
                      "estimated_mins": "30", "micro_action": "x"},
    )
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    reentered = {"done": False}

    def _update_status_then_reenter(page_id, status):
        # AのNotion書き込み中に、Bの[着手]が割り込む(Boltのスレッドプール相当)
        if not reentered["done"]:
            reentered["done"] = True
            agent.on_start(mocker.MagicMock(), _button_body("B", "2.2"), client)
        return None

    mocker.patch.object(agent.notion, "update_status", side_effect=_update_status_then_reenter)

    agent.on_start(mocker.MagicMock(), _button_body("A", "1.1"), client)

    assert len(_running_timers()) <= 1, (
        f"同時進行が2件通っている: {_running_timers()}"
    )


def test_start_still_works_when_nothing_else_is_running(mocker):
    """回帰防止: 衝突が無ければ従来どおり着手できる。"""
    agent.STATE["timers"] = {}
    mocker.patch.object(
        agent.notion, "get_task",
        return_value={"status": agent.STATUS_READY, "slack_user": "U1", "task_name": "t",
                      "due_date": "2026-09-30", "priority": "P1 (週内必須)",
                      "estimated_mins": "30", "micro_action": "x"},
    )
    mocker.patch.object(agent.notion, "update_status", return_value=None)
    client = mocker.MagicMock()
    client.chat_update.return_value = {"ts": "1.1"}

    agent.on_start(mocker.MagicMock(), _button_body("solo", "1.1"), client)

    assert agent.STATE["timers"]["solo"]["state"] == "running"


def test_claim_is_released_when_notion_write_is_queued(mocker):
    """Notion書き込みがキュー投入された場合、着手を確定させない(確保を戻す)。"""
    agent.STATE["timers"] = {}
    mocker.patch.object(
        agent.notion, "get_task",
        return_value={"status": agent.STATUS_READY, "slack_user": "U1"},
    )
    mocker.patch.object(
        agent.notion, "update_status",
        side_effect=agent.NotionTaskError("一時障害", code="service_unavailable"),
    )
    client = mocker.MagicMock()

    agent.on_start(mocker.MagicMock(), _button_body("queued", "1.1"), client)

    assert "queued" not in _running_timers(), (
        "Notion書き込みが未確定なのにローカルで着手済みになっている"
    )
