"""G-2: リマインダ1件の例外で、起動不能ループ／全リマインダ停止にならないこと。

`_process_reminder_entry` はエントリのpopを最後(chat_postMessageの後)に行うため、
投稿が失敗するとエントリが残り続ける。ループが例外を捕捉していないと:
  - 起動時掃引(`main()`がSocket Mode接続前に呼ぶ)で例外 → プロセス終了 →
    Docker再起動 → state.jsonから同じエントリが復元されて再び死ぬ(復旧不能)
  - 起動後も毎分ループ先頭で死に、以降のリマインダが二度と発火しない
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from slack_sdk.errors import SlackApiError

import agent

TZ = ZoneInfo("Asia/Tokyo")


def _reminder(job_id, channel="C_DEAD", *, kind="start_reminder", page_id=None):
    past = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    return job_id, {
        "kind": kind,
        "page_id": page_id,
        "channel": channel,
        "thread_ts": "1.1",
        "task_name": f"タスク {job_id}",
        "micro_action": "x",
        "run_at": past,
    }


def _channel_not_found(*args, **kwargs):
    raise SlackApiError("channel_not_found", response={"error": "channel_not_found"})


def test_startup_sweep_does_not_propagate_channel_not_found(mocker):
    """再現A(致命): 起動時掃引の例外がmain()まで抜けるとSocket Mode接続前に
    プロセスが死に、再起動しても同じエントリで死に続けて復旧不能になる。"""
    jid, entry = _reminder("reminder:dead")
    agent.STATE["reminders"] = {jid: entry}
    client = mocker.MagicMock()
    client.chat_postMessage.side_effect = _channel_not_found

    agent._run_startup_reminder_sweep(client)  # 例外が抜けないこと自体がアサーション


def test_failing_reminder_does_not_block_the_others(mocker):
    """再現B: 1件の例外で後続のリマインダが発火しなくなる。"""
    bad_id, bad = _reminder("reminder:bad", channel="C_DEAD")
    good_id, good = _reminder("reminder:good", channel="C_OK")
    agent.STATE["reminders"] = {bad_id: bad, good_id: good}

    client = mocker.MagicMock()

    def _post(**kwargs):
        if kwargs.get("channel") == "C_DEAD":
            _channel_not_found()
        return {"ts": "1.1"}

    client.chat_postMessage.side_effect = _post

    agent._process_due_reminders(client)

    posted_channels = [c.kwargs.get("channel") for c in client.chat_postMessage.call_args_list]
    assert "C_OK" in posted_channels, "失敗した1件が後続のリマインダを止めている"


def test_repeatedly_failing_reminder_is_eventually_quarantined(mocker):
    """恒久的に失敗するエントリは、閾値を超えたら退避して無限ループを断ち切る。"""
    jid, entry = _reminder("reminder:dead")
    agent.STATE["reminders"] = {jid: entry}
    client = mocker.MagicMock()
    client.chat_postMessage.side_effect = _channel_not_found

    for _ in range(agent._REMINDER_MAX_FAILURES + 1):
        agent._process_due_reminders(client)

    assert jid not in agent.STATE.get("reminders", {}), "失敗し続けるエントリが退避されていない"


def test_quarantined_reminder_is_reported_to_alerts(mocker):
    jid, entry = _reminder("reminder:dead")
    agent.STATE["reminders"] = {jid: entry}
    client = mocker.MagicMock()

    def _post(**kwargs):
        if kwargs.get("channel") == agent.CHANNEL_ALERTS_ID:
            return {"ts": "1.1"}
        _channel_not_found()

    client.chat_postMessage.side_effect = _post

    for _ in range(agent._REMINDER_MAX_FAILURES + 1):
        agent._process_due_reminders(client)

    alerts = [c for c in client.chat_postMessage.call_args_list if c.kwargs.get("channel") == agent.CHANNEL_ALERTS_ID]
    assert alerts, "退避が#alertsに通知されていない"


def test_transient_failure_keeps_entry_for_retry(mocker):
    """一時的な失敗(閾値未満)ではエントリを捨てない。"""
    jid, entry = _reminder("reminder:flaky")
    agent.STATE["reminders"] = {jid: entry}
    client = mocker.MagicMock()
    client.chat_postMessage.side_effect = _channel_not_found

    agent._process_due_reminders(client)

    assert jid in agent.STATE.get("reminders", {}), "1回の失敗でエントリを失っている"
