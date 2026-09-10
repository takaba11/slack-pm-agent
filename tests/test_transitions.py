import pytest

import agent


@pytest.mark.parametrize(
    "action",
    ["start_task", "pause_task", "resume_task", "complete_task", "consult_task", "postpone_task"],
)
def test_done_rejects_all_actions(action):
    assert agent._validate_transition(action, agent.STATUS_DONE, None) is not None


@pytest.mark.parametrize(
    "current_status",
    [agent.STATUS_READY, agent.STATUS_BLOCKED, agent.STATUS_DEFERRED],
)
def test_start_task_allowed_from_ready_blocked_deferred(current_status):
    """C-1: Blocked/DeferredからもIn Progressへの復帰(着手)を許可する。"""
    assert agent._validate_transition("start_task", current_status, None) is None


def test_start_task_rejected_from_in_progress():
    assert agent._validate_transition("start_task", agent.STATUS_IN_PROGRESS, None) is not None


def test_complete_task_allowed_from_any_non_done_status():
    """F-6(2026-08-30の実機確認): 以前はIn Progressからしか完了できず、着手を押して
    いないタスクは完了報告に到達できなかった(着手自体がWIP制限で塞がれていると詰む)。
    Done以外のどの状態からも完了を許可する。実績が未計測の場合は完了報告モーダルで
    自己申告として回収されるため、実測との区別は失われない。"""
    assert agent._validate_transition("complete_task", agent.STATUS_IN_PROGRESS, "running") is None
    assert agent._validate_transition("complete_task", agent.STATUS_READY, None) is None
    assert agent._validate_transition("complete_task", agent.STATUS_BLOCKED, None) is None
    assert agent._validate_transition("complete_task", agent.STATUS_DEFERRED, None) is None
    # Doneのみが恒久的な終端であることは変わらない(C-1)。
    assert agent._validate_transition("complete_task", agent.STATUS_DONE, None) is not None


def test_complete_task_allowed_even_without_timer():
    """異常系: タイマーが存在しない(timer_state=None)場合でも、Notionステータスが
    In Progressなら完了を許可する(再起動でタイマーが消えた等の復旧経路)。"""
    assert agent._validate_transition("complete_task", agent.STATUS_IN_PROGRESS, None) is None


def test_pause_only_allowed_while_running():
    assert agent._validate_transition("pause_task", agent.STATUS_IN_PROGRESS, "running") is None
    assert agent._validate_transition("pause_task", agent.STATUS_IN_PROGRESS, "paused") is not None
    assert agent._validate_transition("pause_task", agent.STATUS_IN_PROGRESS, None) is not None


def test_resume_only_allowed_while_paused():
    assert agent._validate_transition("resume_task", agent.STATUS_IN_PROGRESS, "paused") is None
    assert agent._validate_transition("resume_task", agent.STATUS_IN_PROGRESS, "running") is not None


def test_start_task_allowed_from_abandoned_timer_state():
    """C-2: 放置GCでabandoned化されたタイマーからも再着手を許可する。"""
    assert agent._validate_transition("start_task", agent.STATUS_BLOCKED, "abandoned") is None


def test_timer_state_done_blocks_everything_even_if_notion_status_differs():
    assert agent._validate_transition("start_task", agent.STATUS_READY, "done") is not None
