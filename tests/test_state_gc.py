"""G-9: GC対象外のステージが多く、スレッドが永久に無反応になる / state.json が増え続ける。

`_GC_TARGET_THREAD_STAGES = {"active", "completed"}` のため、awaiting_* や
collecting、pending_write は何日経っても削除されない。実データ(data/state.json)でも
スレッドエントリ8件のうち5件がGC不能なステージだった。

最悪ケース: `_register_new_task` が `STATE[key] = {"stage": "pending_write", ...}` に
置き換えて pending_task を捨てる。その書き込みが PENDING_WRITE_MAX_ATTEMPTS を
使い切って failed_writes に落ちると、そのスレッドキーを消す処理がどこにも無い。
以後 `on_message` はそのスレッドの全発言に 👀 を付けるだけで何も返さなくなり、
ユーザーは登録もできず脱出もできず、説明も受けられない。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import agent

TZ = ZoneInfo("Asia/Tokyo")


def _old(days):
    return (datetime.now(TZ) - timedelta(days=days)).isoformat()


@pytest.mark.parametrize(
    "stage", ["awaiting_start_time", "awaiting_approval", "awaiting_bottleneck",
              "awaiting_postpone", "collecting", "pending_write"]
)
def test_every_thread_stage_is_eventually_garbage_collected(stage):
    """全ステージが期限付きでGC対象になること。"""
    key = agent._key("C1", f"gc-{stage}")
    agent.STATE[key] = {"stage": stage, "updated_at": _old(60)}

    agent._gc_stale_active_entries()

    assert key not in agent.STATE, f"stage={stage} が永久に残る"


@pytest.mark.parametrize("stage", ["active", "awaiting_start_time", "collecting"])
def test_recent_entries_are_not_collected(stage):
    """回帰防止: 新しいエントリは消さない。"""
    key = agent._key("C1", f"fresh-{stage}")
    agent.STATE[key] = {"stage": stage, "updated_at": agent._iso_now()}

    agent._gc_stale_active_entries()

    assert key in agent.STATE


def test_entry_without_updated_at_is_still_collectable():
    """`on_consult` / `on_postpone` が書く awaiting_* には updated_at が無かったため、
    対象ステージを広げるだけでは救えない。updated_at 欠落エントリも回収できること。"""
    key = agent._key("C1", "no-updated-at")
    agent.STATE[key] = {"stage": "awaiting_bottleneck", "page_id": "p1"}  # updated_at 無し

    agent._gc_stale_active_entries()

    assert key not in agent.STATE, "updated_atが無いエントリが永久に残る"


def test_all_state_writes_include_updated_at():
    """(b) STATE[key] を書く全経路が updated_at を入れること をソースで確認する。

    正規表現だとdocstring内の説明文まで拾ってしまうため、astで実際の代入式だけを
    対象にする。"""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(agent.__file__).read_text(encoding="utf-8"), filename="agent.py")
    missing = []
    found = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        for target in node.targets:
            if not (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "STATE"
                and isinstance(target.slice, ast.Name)
                and target.slice.id == "key"
            ):
                continue
            found += 1
            keys = {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
            if "updated_at" not in keys:
                missing.append((node.lineno, sorted(keys)))

    assert found, "STATE[key]への辞書代入を抽出できていない"
    assert not missing, f"updated_atを入れずにSTATE[key]を書いている箇所がある(行番号, キー): {missing}"


def test_failed_writes_are_eventually_purged():
    """(c) failed_writes に保持期間を設ける(無制限に貯まらない)。"""
    agent.STATE["failed_writes"] = {
        "old": {"op": "update_status", "payload": {}, "created_at": _old(90)},
        "recent": {"op": "update_status", "payload": {}, "created_at": agent._iso_now()},
    }

    agent._gc_stale_active_entries()

    remaining = agent.STATE.get("failed_writes", {})
    assert "old" not in remaining, "failed_writesが永久に残る"
    assert "recent" in remaining


def test_timer_without_updated_at_is_collectable():
    """実データに `state: None` かつ updated_at 無しのタイマーが存在した。
    `_gc_stale_timers` は updated_at 必須のため回収できていなかった。"""
    agent.STATE["timers"] = {
        "orphan": {"state": None, "task_name": "updated_at無し"},  # updated_at 無し
    }

    agent._gc_stale_timers()

    assert "orphan" not in agent.STATE.get("timers", {}), "updated_atが無いタイマーが永久に残る"


def test_running_timer_is_never_collected():
    """回帰防止: 進行中のタイマーは消さない。"""
    agent.STATE["timers"] = {
        "live": {"state": "running", "updated_at": _old(60), "task_name": "進行中"},
    }

    agent._gc_stale_timers()

    assert "live" in agent.STATE["timers"]


# ---------------------------------------------------------------------------
# G-9(d): pending_write が最終失敗したらスレッドキーを解放し、ユーザーに通知する
# ---------------------------------------------------------------------------

def test_thread_is_released_and_user_notified_when_create_task_finally_fails(mocker):
    """`_register_new_task` は STATE[key] を {"stage": "pending_write"} に置き換えて
    pending_task を捨てる。その書き込みが failed_writes に落ちたとき、スレッドキーを
    解放しないと on_message は 👀 を付けるだけで何も返さなくなり、ユーザーは登録も
    脱出もできず、説明も受けられない。"""
    channel, thread_ts = "C1", "9001.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "pending_write", "updated_at": agent._iso_now()}

    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    agent.STATE["pending_writes"] = {
        "create_task:C1:9001.001": {
            "op": "create_task",
            "payload": {"task_name": "t", "due_date": "2026-09-30", "priority": "P1 (週内必須)",
                        "estimated_mins": 30, "micro_action": "x"},
            "channel": channel, "thread_ts": thread_ts,
            "attempts": agent.PENDING_WRITE_MAX_ATTEMPTS,  # 次の失敗で上限超過
            "created_at": past, "next_retry_at": past,
        }
    }
    mocker.patch.object(
        agent.notion, "create_task",
        side_effect=agent.NotionTaskError("まだ落ちている", code="service_unavailable"),
    )
    client = mocker.MagicMock()
    client.chat_postMessage.return_value = {"ts": "1.1"}

    agent._flush_pending_writes(client)

    assert agent.STATE.get(key, {}).get("stage") != "pending_write", (
        "最終失敗後もpending_writeのまま残り、スレッドが永久に無反応になる"
    )
    thread_posts = [c for c in client.chat_postMessage.call_args_list
                    if c.kwargs.get("thread_ts") == thread_ts]
    assert thread_posts, "ユーザーに失敗が通知されていない"


def test_thread_is_released_on_permanent_error_too(mocker):
    """恒久エラー(キュー対象外)で failed_writes に落ちた場合も同様に解放する。"""
    channel, thread_ts = "C1", "9002.001"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "pending_write", "updated_at": agent._iso_now()}

    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    agent.STATE["pending_writes"] = {
        "create_task:C1:9002.001": {
            "op": "create_task",
            "payload": {"task_name": "t", "due_date": "2026-09-30", "priority": "P1 (週内必須)",
                        "estimated_mins": 30, "micro_action": "x"},
            "channel": channel, "thread_ts": thread_ts,
            "attempts": 1, "created_at": past, "next_retry_at": past,
        }
    }
    mocker.patch.object(
        agent.notion, "create_task",
        side_effect=agent.NotionTaskError("恒久的な拒否", code="validation_error"),
    )
    client = mocker.MagicMock()
    client.chat_postMessage.return_value = {"ts": "1.1"}

    agent._flush_pending_writes(client)

    assert agent.STATE.get(key, {}).get("stage") != "pending_write"
