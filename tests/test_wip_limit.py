from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent

TZ = ZoneInfo("Asia/Tokyo")


def test_wip_conflict_when_other_task_running():
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "other": {"state": "running", "task_name": "進行中タスク", "current_start": (now - timedelta(minutes=15)).isoformat(), "segments": []}
    }
    conflict = agent._find_wip_conflict("this-page", now)
    assert conflict is not None
    assert conflict["task_name"] == "進行中タスク"
    assert conflict["elapsed_mins"] == 15


def test_wip_conflict_when_other_task_paused():
    """paused状態も進行中として扱い、着手をブロックする。"""
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "other": {
            "state": "paused",
            "task_name": "休憩中タスク",
            "segments": [{"start": (now - timedelta(minutes=20)).isoformat(), "end": (now - timedelta(minutes=5)).isoformat()}],
            "paused_at": (now - timedelta(minutes=5)).isoformat(),
        }
    }
    conflict = agent._find_wip_conflict("this-page", now)
    assert conflict is not None
    assert conflict["task_name"] == "休憩中タスク"


def test_wip_no_conflict_when_no_other_active_task():
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "other-done": {"state": "done", "task_name": "完了済み"},
        "other-abandoned": {"state": "abandoned", "task_name": "放置"},
    }
    assert agent._find_wip_conflict("this-page", now) is None


def test_wip_excludes_self():
    now = datetime(2026, 8, 20, 10, 0, tzinfo=TZ)
    agent.STATE["timers"] = {
        "this-page": {"state": "running", "task_name": "自分自身", "current_start": now.isoformat(), "segments": []}
    }
    assert agent._find_wip_conflict("this-page", now) is None
