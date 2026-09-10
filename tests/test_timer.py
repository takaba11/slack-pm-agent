from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent
import pure

TZ = ZoneInfo("Asia/Tokyo")


def test_full_cycle_start_pause_resume_complete():
    """着手→休憩→再開→完了の一連の遷移で、実績分数と休憩分数が正しいこと。"""
    entry = {}
    t0 = datetime(2026, 8, 20, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    assert entry["state"] == "running"
    assert entry["current_start"] == t0.isoformat()

    t1 = t0 + timedelta(minutes=30)
    agent._timer_pause(entry, t1)
    assert entry["state"] == "paused"
    assert entry["segments"] == [{"start": t0.isoformat(), "end": t1.isoformat()}]
    assert "current_start" not in entry

    t2 = t1 + timedelta(minutes=10)
    agent._timer_resume(entry, t2)
    assert entry["state"] == "running"
    assert entry["break_secs"] == 600.0
    assert "paused_at" not in entry

    t3 = t2 + timedelta(minutes=45)
    agent._timer_complete(entry, t3)
    assert entry["state"] == "done"
    assert agent._timer_actual_mins(entry) == 75  # 30 + 45
    assert agent._timer_break_mins(entry) == 10


def test_multiple_pause_resume_cycles_accumulate_break():
    entry = {}
    t0 = datetime(2026, 8, 20, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    agent._timer_pause(entry, t0 + timedelta(minutes=20))
    agent._timer_resume(entry, t0 + timedelta(minutes=25))  # 5分休憩
    agent._timer_pause(entry, t0 + timedelta(minutes=40))
    agent._timer_resume(entry, t0 + timedelta(minutes=50))  # 10分休憩
    agent._timer_complete(entry, t0 + timedelta(minutes=60))

    assert agent._timer_actual_mins(entry) == 45  # 20 + 15 + 10
    assert agent._timer_break_mins(entry) == 15  # 5 + 10


def test_complete_without_ever_pausing():
    entry = {}
    t0 = datetime(2026, 8, 20, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    agent._timer_complete(entry, t0 + timedelta(minutes=25))
    assert agent._timer_actual_mins(entry) == 25
    assert agent._timer_break_mins(entry) == 0


def test_elapsed_seconds_while_running_includes_open_segment():
    entry = {}
    t0 = datetime(2026, 8, 20, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    now = t0 + timedelta(minutes=12)
    assert agent._timer_elapsed_seconds(entry, now) == 720.0


def test_current_break_seconds_while_paused():
    entry = {}
    t0 = datetime(2026, 8, 20, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    agent._timer_pause(entry, t0 + timedelta(minutes=10))
    now = t0 + timedelta(minutes=15)  # 5分休憩中
    assert agent._timer_current_break_seconds(entry, now) == 300.0


def test_timer_abandon_discards_open_segment_and_preserves_history():
    """C-2: 放置GCは進行中セグメントを記録せず破棄し、過去のsegmentsは保持する。"""
    entry = {"segments": [{"start": "2026-08-19T09:00:00+09:00", "end": "2026-08-19T09:30:00+09:00"}]}
    t_resume = datetime(2026, 8, 19, 10, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t_resume)  # 再開(2件目のセグメント開始)
    agent._timer_abandon(entry, t_resume + timedelta(hours=25))
    assert entry["state"] == "abandoned"
    assert "current_start" not in entry
    # 放置していた分は記録されない = 最初のsegmentのみ残る
    assert agent._timer_actual_mins(entry) == 30


def test_timer_abandon_from_paused_keeps_recorded_segments():
    entry = {}
    t0 = datetime(2026, 8, 19, 9, 0, 0, tzinfo=TZ)
    agent._timer_start(entry, t0)
    agent._timer_pause(entry, t0 + timedelta(minutes=40))
    agent._timer_abandon(entry, t0 + timedelta(hours=25))
    assert entry["state"] == "abandoned"
    assert agent._timer_actual_mins(entry) == 40


# ---------------------------------------------------------------------------
# G-3: 休憩中に完了/放置GCされた場合、進行中の休憩を捨てない
#
# 既存テストは pause→resume→complete しか通しておらず、休憩中のまま終了する経路
# (complete_task は ACTION_ALLOWED_TIMER_STATES に含まれず paused でも押せる)が
# 検証されていなかった。_timer_resume は paused_at から break_secs に積むのに、
# _timer_complete / _timer_abandon は paused_at を pop するだけで捨てていた。
# 結果、30分休んでも break_mins=0 が actual_source="timer" の実測値として
# Notion に書かれ、「不明な値を0と断定しない」という設計原則に反していた。
# ---------------------------------------------------------------------------

def test_complete_while_paused_counts_the_in_progress_break():
    start = datetime(2026, 8, 31, 10, 0, tzinfo=TZ)
    paused = datetime(2026, 8, 31, 10, 30, tzinfo=TZ)
    done = datetime(2026, 8, 31, 11, 0, tzinfo=TZ)

    entry = {}
    pure._timer_start(entry, start)
    pure._timer_pause(entry, paused)
    pure._timer_complete(entry, done)

    assert pure._timer_actual_mins(entry) == 30
    assert pure._timer_break_mins(entry) == 30, "休憩中に完了した30分が捨てられている"


def test_abandon_while_paused_counts_the_in_progress_break():
    start = datetime(2026, 8, 31, 10, 0, tzinfo=TZ)
    paused = datetime(2026, 8, 31, 10, 30, tzinfo=TZ)
    gc_at = datetime(2026, 8, 31, 12, 0, tzinfo=TZ)

    entry = {}
    pure._timer_start(entry, start)
    pure._timer_pause(entry, paused)
    pure._timer_abandon(entry, gc_at)

    assert pure._timer_actual_mins(entry) == 30
    assert pure._timer_break_mins(entry) == 90


def test_complete_while_running_leaves_break_untouched():
    """running のまま完了した場合は休憩ゼロのまま(回帰防止)。"""
    start = datetime(2026, 8, 31, 10, 0, tzinfo=TZ)
    done = datetime(2026, 8, 31, 10, 45, tzinfo=TZ)

    entry = {}
    pure._timer_start(entry, start)
    pure._timer_complete(entry, done)

    assert pure._timer_actual_mins(entry) == 45
    assert pure._timer_break_mins(entry) == 0


def test_complete_while_paused_adds_to_existing_break_total():
    """既に確定済みの休憩がある場合、進行中の休憩はそれに加算される。"""
    start = datetime(2026, 8, 31, 9, 0, tzinfo=TZ)
    pause1 = datetime(2026, 8, 31, 9, 30, tzinfo=TZ)
    resume1 = datetime(2026, 8, 31, 9, 40, tzinfo=TZ)   # 休憩10分が確定
    pause2 = datetime(2026, 8, 31, 10, 0, tzinfo=TZ)
    done = datetime(2026, 8, 31, 10, 20, tzinfo=TZ)      # 進行中の休憩20分

    entry = {}
    pure._timer_start(entry, start)
    pure._timer_pause(entry, pause1)
    pure._timer_resume(entry, resume1)
    pure._timer_pause(entry, pause2)
    pure._timer_complete(entry, done)

    assert pure._timer_break_mins(entry) == 30
    assert pure._timer_actual_mins(entry) == 50
