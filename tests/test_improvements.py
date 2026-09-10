"""User-facing acceptance cases for the five requested improvements."""
import copy
import json
import socket
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

import agent
import notion_task_client as ntc
import scheduler
from notification_policy import NotificationPolicy, task_notification_blocks

NOW = datetime(2026, 9, 7, 10, 0, tzinfo=ZoneInfo("Asia/Tokyo"))


def task(pid="p1", owner="U1", status="Ready"):
    return dict(id=pid, task_name="資料を作る", status=status, priority="P1 (週内必須)",
                due_date="2026-09-07", scheduled_start="2026-09-07T10:00:00+09:00",
                estimated_mins=30, micro_action=None, slack_user=owner)


def payload():
    return dict(task_name="資料を作る", priority="P1 (週内必須)", due_date="2026-09-07",
                estimated_mins=30, micro_action=None, slack_user_id="U1",
                request_id="C1:1.0", scheduled_start="2026-09-07T10:00:00+09:00")


def full_schema():
    result = {k: {"type": v} for k, v in ntc.EXPECTED_PROPERTY_TYPES.items()}
    for name, values in {"Status": ntc.VALID_STATUSES, "Priority": ntc.VALID_PRIORITIES,
                         "Actual Source": {"timer", "self_report"},
                         "Time Block": {"0:00-7:00", "7:00-12:00", "12:00-18:00", "18:00-24:00"}}.items():
        kind = result[name]["type"]
        result[name][kind] = {"options": [{"name": v} for v in values]}
    result["Agent Request"] = {"type": "rich_text"}
    return result


@pytest.fixture
def notion_client(mocker):
    c = ntc.NotionTaskClient("dummy", "db", data_source_id="ds")
    mocker.patch.object(c, "_schema_properties", return_value=full_schema())
    return c


def test_network_is_really_blocked():
    with pytest.raises(AssertionError, match="Network access"):
        socket.create_connection(("example.com", 443))
    with socket.socket() as sock:
        with pytest.raises(AssertionError, match="Network access"):
            sock.connect(("127.0.0.1", 443))


def test_docker_copies_every_local_import():
    import ast
    root = Path(agent.__file__).parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    copied = set()
    for line in dockerfile.splitlines():
        if line.startswith("COPY "):
            copied.update(line.split()[1:-1])
    for name in ("agent.py", "scheduler.py", "notion_task_client.py", "notification_policy.py", "pure.py"):
        assert name in copied
        for node in ast.walk(ast.parse((root / name).read_text(encoding="utf-8-sig"))):
            modules = [node.module] if isinstance(node, ast.ImportFrom) else ([x.name for x in node.names] if isinstance(node, ast.Import) else [])
            for module in modules:
                if module and (root / (module + ".py")).exists():
                    assert module + ".py" in copied


def test_valid_schema_passes(notion_client):
    assert notion_client.validate_schema(strict=True) == []


@pytest.mark.parametrize("change", ["missing", "wrong_type", "missing_request", "missing_option", "unavailable"])
def test_strict_schema_blocks_unsafe_start(notion_client, change):
    schema = full_schema()
    if change == "missing":
        del schema["Actual Mins"]
    elif change == "wrong_type":
        schema["Status"]["type"] = "select"
    elif change == "missing_request":
        del schema["Agent Request"]
    elif change == "missing_option":
        schema["Time Block"]["select"]["options"] = []
    else:
        schema = {}
    notion_client._schema_properties.return_value = schema
    with pytest.raises(ntc.NotionTaskError):
        notion_client.validate_schema(strict=True)


def test_registration_retry_reuses_remote_request(notion_client, mocker):
    query = mocker.patch.object(notion_client, "_query_all", return_value=[{"id": "existing"}])
    create = mocker.patch.object(notion_client, "_call_no_retry")
    assert notion_client.create_task(**payload()) == "existing"
    create.assert_not_called()
    assert query.call_args.args[0]["rich_text"]["equals"] == "C1:1.0"


def test_registration_saves_request_with_page(notion_client, mocker):
    mocker.patch.object(notion_client, "_query_all", return_value=[])
    create = mocker.patch.object(notion_client, "_call_no_retry", return_value={"id": "new"})
    assert notion_client.create_task(**payload()) == "new"
    assert create.call_args.kwargs["properties"]["Agent Request"]["rich_text"][0]["text"]["content"] == "C1:1.0"


def ready_to_retry():
    for entry in agent.STATE.get("pending_writes", {}).values():
        entry["next_retry_at"] = "2026-01-01T00:00:00+09:00"


def restart_state():
    restored = json.loads(agent.STATE_FILE.read_text(encoding="utf-8"))
    agent.STATE.clear()
    agent.STATE.update(restored)


@freeze_time(NOW)
def test_journal_exists_before_remote_call():
    data = payload()
    def create():
        saved = json.loads(agent.STATE_FILE.read_text(encoding="utf-8"))
        assert next(iter(saved["pending_writes"].values()))["payload"] == data
        return "p1"
    assert agent._durable_write("create_task", data, "C1", "1.0", create) == "p1"
    assert next(iter(agent.STATE["pending_writes"].values()))["created_page_id"] == "p1"


@freeze_time(NOW)
def test_registration_recovers_after_slack_failure_and_restart():
    data = payload()
    client = MagicMock()
    client.chat_postMessage.side_effect = RuntimeError("Slack down")
    agent.notion.create_task.return_value = "p1"
    agent._durable_write("create_task", data, "C1", "1.0", lambda: agent.notion.create_task(**data))
    ready_to_retry()
    agent._flush_pending_writes(client)
    assert agent.STATE["pending_writes"]
    restart_state()
    client.chat_postMessage.side_effect = None
    client.chat_postMessage.return_value = {"ts": "2.0"}
    agent._flush_pending_writes(client)
    agent.notion.create_task.assert_called_once()
    assert not agent.STATE["pending_writes"]
    assert agent.STATE["C1:1.0"]["page_id"] == "p1"
    assert agent.STATE["timers"]["p1"]["message_ts"] == "2.0"
    assert any(r["page_id"] == "p1" for r in agent.STATE["reminders"].values())


@freeze_time(NOW)
def test_direct_registration_slack_failure_is_recovered_without_new_page():
    client = MagicMock()
    client.chat_postMessage.side_effect = RuntimeError("Slack down")
    agent.notion.create_task.return_value = "p1"
    with pytest.raises(RuntimeError):
        agent._register_new_task(client, "C1", "1.0", agent._key("C1", "1.0"), "U1", payload(), NOW + timedelta(hours=1), False, "7:00-12:00")
    assert agent.STATE["pending_writes"]
    restart_state()
    ready_to_retry()
    client.chat_postMessage.side_effect = None
    client.chat_postMessage.return_value = {"ts": "2.0"}
    agent._flush_pending_writes(client)
    agent.notion.create_task.assert_called_once()
    assert not agent.STATE["pending_writes"]
    assert any(r["page_id"] == "p1" for r in agent.STATE["reminders"].values())


@freeze_time(NOW)
def test_completion_recovery_uses_original_stop_time(mocker):
    timer = {"channel": "C1", "thread_ts": "1.0", "owner_user_id": "U1"}
    agent._timer_start(timer, NOW - timedelta(minutes=30))
    agent.STATE["timers"] = {"p1": timer}
    agent.STATE["reminders"] = {"r1": {"page_id": "p1"}}
    agent.notion.complete_task.side_effect = ntc.NotionTaskError("offline", code="transport_error")
    client = MagicMock()
    agent._complete_task_flow(client, "C1", "1.0", agent._key("C1", "1.0"), "p1")
    assert timer["state"] == "running"
    restart_state()
    agent.notion.complete_task.side_effect = None
    mocker.patch.object(agent, "_rerender_card")
    with freeze_time(NOW + timedelta(hours=2)):
        agent._flush_pending_writes(client)
    assert agent.STATE["timers"]["p1"]["state"] == "done"
    assert agent._timer_actual_mins(agent.STATE["timers"]["p1"]) == 30
    assert agent.STATE[agent._key("C1", "1.0")]["stage"] == "completed"
    assert not agent.STATE["reminders"]
    assert not agent.STATE["pending_writes"]
    assert agent.notion.complete_task.call_args.kwargs["actual_mins"] == 30


@freeze_time(NOW)
def test_completion_slack_failure_does_not_repeat_remote_write(mocker):
    client = MagicMock()
    client.chat_postMessage.side_effect = RuntimeError("Slack down")
    mocker.patch.object(agent, "_rerender_card")
    with pytest.raises(RuntimeError):
        agent._complete_task_flow(client, "C1", "1.0", agent._key("C1", "1.0"), "p1", actual_mins_override=20)
    restart_state()
    ready_to_retry()
    client.chat_postMessage.side_effect = None
    agent._flush_pending_writes(client)
    agent.notion.complete_task.assert_called_once()
    assert agent.STATE[agent._key("C1", "1.0")]["stage"] == "completed"
    assert not agent.STATE["pending_writes"]


@pytest.mark.parametrize("level,expected", [("off", set()), ("gentle", {"start_reminder", "daily"}),
    ("standard", {"start_reminder", "daily", "chase15", "long_break"}),
    ("strict", {"start_reminder", "daily", "chase15", "chase30", "long_break", "overdue"})])
def test_notification_levels(level, expected):
    policy = NotificationPolicy(level=level)
    kinds = {"start_reminder", "daily", "chase15", "chase30", "long_break", "overdue"}
    assert {k for k in kinds if policy.allows(k)} == expected


def test_working_hours_weekend_and_overnight():
    p = NotificationPolicy("09:00", "18:00", "0,1,2,3,4")
    assert p.is_working(NOW)
    assert not p.is_working(NOW.replace(hour=18))
    saturday = NOW + timedelta(days=5)
    assert p.next_working(saturday) == NOW.replace(hour=9) + timedelta(days=7)
    night = NotificationPolicy("22:00", "06:00", "4")
    assert night.is_working(saturday.replace(hour=2))
    assert not night.is_working(saturday.replace(hour=6))


@pytest.mark.parametrize("kwargs", [{"start": "9:00"}, {"end": "25:00"}, {"weekdays": "7"}, {"weekdays": ""}, {"level": "loud"}])
def test_invalid_policy_is_rejected(kwargs):
    with pytest.raises(ValueError):
        NotificationPolicy(**kwargs)


def settings(level="standard"):
    return SimpleNamespace(work_start="09:00", work_end="18:00", work_days="0,1,2,3,4", notification_level=level)


@freeze_time(NOW)
def test_reminder_outside_hours_is_postponed_without_io(monkeypatch):
    monkeypatch.setattr(agent, "SETTINGS", settings())
    entry = dict(page_id="p1", channel="C1", thread_ts="1.0", kind="start_reminder", task_name="task")
    agent.STATE["reminders"] = {"r": entry}
    client = MagicMock()
    agent._process_reminder_entry(client, "r", entry, NOW.replace(hour=23))
    client.chat_postMessage.assert_not_called()
    agent.notion.get_task.assert_not_called()
    assert agent.STATE["reminders"]["r"]["run_at"].startswith("2026-09-08T09:00")


@freeze_time(NOW)
def test_standard_reminder_has_actions_and_only_one_chase(monkeypatch):
    monkeypatch.setattr(agent, "SETTINGS", settings())
    agent.notion.get_task.return_value = task()
    entry = dict(page_id="p1", channel="C1", thread_ts="1.0", kind="start_reminder", task_name="task")
    agent.STATE["reminders"] = {"r": entry}
    client = MagicMock()
    agent._process_reminder_entry(client, "r", entry, NOW)
    actions = client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"]
    assert {a["action_id"] for a in actions} == {"today_start_task", "today_postpone_task", "skip_today"}
    assert {r["kind"] for r in agent.STATE["reminders"].values()} == {"chase15"}


def test_today_query_is_scoped_and_paginated(notion_client, mocker):
    query = mocker.patch.object(notion_client, "_query_all", return_value=[])
    notion_client.get_today_tasks("U1", NOW.date())
    filters = query.call_args.args[0]["and"]
    assert filters[0]["rich_text"]["equals"] == "U1"
    assert len(filters[2]["or"]) == 3


def test_today_list_pages_are_bounded_and_private():
    agent.notion.get_today_tasks.return_value = [task(str(i)) for i in range(20)]
    client = MagicMock()
    ack = MagicMock()
    agent.on_today_command(ack, {"user_id": "U1", "channel_id": "C1"}, client)
    ack.assert_called_once()
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert kwargs["user"] == "U1"
    assert len(kwargs["blocks"]) <= 50
    assert sum(b["type"] == "actions" for b in kwargs["blocks"]) == 9
    agent.notion.get_today_tasks.assert_called_with("U1")
    respond = MagicMock()
    body = {"user": {"id": "U1"}, "channel": {"id": "C1"}, "actions": [{"value": "8"}]}
    agent.on_today_page(MagicMock(), body, client, respond)
    assert respond.call_args.kwargs["replace_original"] is True
    assert respond.call_args.kwargs["response_type"] == "ephemeral"


def body(action="today_start_task", user="U1"):
    return {"user": {"id": user}, "channel": {"id": "C1"}, "message": {"ts": "99.0"},
            "trigger_id": "trigger", "actions": [{"action_id": action, "value": "p1"}]}


def test_today_actions_use_original_task_thread(mocker):
    agent.notion.get_task.return_value = task()
    agent.STATE["timers"] = {"p1": {"channel": "C_INBOX", "thread_ts": "1.0"}}
    handler = mocker.patch.object(agent, "on_start")
    agent.on_today_action(MagicMock(), body(), MagicMock())
    forwarded = handler.call_args.args[1]
    assert agent._button_context(forwarded) == ("p1", "C_INBOX", "1.0")


def test_today_actions_reject_another_user(mocker):
    agent.notion.get_task.return_value = task()
    handler = mocker.patch.object(agent, "on_start")
    client = MagicMock()
    agent.on_today_action(MagicMock(), body(user="intruder"), client)
    handler.assert_not_called()
    client.chat_postMessage.assert_not_called()
    client.chat_postEphemeral.assert_called_once()


@freeze_time(NOW)
def test_skip_today_cancels_schedule_and_reminders(mocker):
    agent.notion.get_task.return_value = task()
    agent.STATE["timers"] = {"p1": {"channel": "C1", "thread_ts": "1.0"}}
    agent.STATE["reminders"] = {"r": {"page_id": "p1"}, "other": {"page_id": "p2"}}
    mocker.patch.object(agent, "_rerender_card")
    agent.on_skip_today(MagicMock(), body("skip_today"), MagicMock())
    agent.notion.defer_task.assert_called_once_with("p1")
    assert agent.STATE["notification_skips"]["p1"] == "2026-09-07"
    assert set(agent.STATE["reminders"]) == {"other"}
    assert not agent.STATE["pending_writes"]


def test_defer_is_one_notion_update(notion_client, mocker):
    call = mocker.patch.object(notion_client, "_call_with_retry")
    notion_client.defer_task("p1")
    props = call.call_args.kwargs["properties"]
    assert props["Status"]["status"]["name"] == "Deferred"
    assert props["Scheduled Start"]["date"] is None
    assert "Due Date" not in props


@freeze_time(NOW)
def test_scheduler_obeys_hours_and_level(mocker):
    fake = mocker.patch.object(scheduler, "BackgroundScheduler").return_value
    morning = mocker.patch.object(scheduler, "_morning_standup")
    patrol = mocker.patch.object(scheduler, "_patrol_overdue")
    scheduler.start(MagicMock(), MagicMock(), "C1", "C2", notification_policy=NotificationPolicy("09:00", "18:00", level="gentle"))
    jobs = {call.kwargs["id"]: call.args[0] for call in fake.add_job.call_args_list}
    jobs["morning_standup"]()
    morning.assert_called_once()
    jobs["patrol_overdue"]()
    patrol.assert_not_called()
    with freeze_time(NOW.replace(hour=23)):
        jobs["morning_standup"]()
    morning.assert_called_once()


def test_overdue_patrol_respects_today_skip(mocker):
    notion = MagicMock()
    notion.get_overdue_open_tasks.return_value = [task()]
    block = mocker.patch.object(scheduler, "block_task")
    scheduler._patrol_overdue(MagicMock(), notion, "C1", skip_task=lambda pid: True)
    block.assert_not_called()


@freeze_time(NOW)
def test_pending_completion_blocks_pause_and_preserves_original_request():
    agent.notion.get_task.return_value = task(status="In Progress")
    agent.STATE["timers"] = {"p1": {"state": "running", "channel": "C1", "thread_ts": "1.0", "current_start": NOW.isoformat()}}
    data = {"page_id": "p1", "end_time": NOW.isoformat(), "actual_mins": 30}
    agent._enqueue_pending_write("complete_task", data, "C1", "1.0", RuntimeError("offline"))
    client = MagicMock()
    agent.on_pause(MagicMock(), body("pause_task"), client)
    assert agent.STATE["timers"]["p1"]["state"] == "running"
    assert next(iter(agent.STATE["pending_writes"].values()))["payload"] == data
    client.chat_postEphemeral.assert_called_once()


@freeze_time(NOW)
def test_recovered_registration_restores_running_timer():
    data = {**payload(), "status": "In Progress", "scheduled_start": (NOW - timedelta(minutes=20)).isoformat()}
    agent._durable_write("create_task", data, "C1", "1.0", lambda: "p1")
    restart_state()
    ready_to_retry()
    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "2.0"}
    agent._flush_pending_writes(client)
    timer = agent.STATE["timers"]["p1"]
    assert timer["state"] == "running"
    assert timer["current_start"] == data["scheduled_start"]
    assert not agent.STATE.get("reminders")


@freeze_time(NOW)
def test_completion_card_failure_remains_retryable(mocker):
    agent.STATE["timers"] = {"p1": {"channel": "C1", "thread_ts": "1.0", "message_ts": "2.0"}}
    agent.notion.get_task.return_value = task(status="Done")
    client = MagicMock()
    client.chat_update.side_effect = RuntimeError("Slack down")
    with pytest.raises(RuntimeError):
        agent._complete_task_flow(client, "C1", "1.0", "C1:1.0", "p1", actual_mins_override=10)
    restart_state()
    ready_to_retry()
    client.chat_update.side_effect = None
    agent._flush_pending_writes(client)
    agent.notion.complete_task.assert_called_once()
    assert not agent.STATE["pending_writes"]
    blocks = client.chat_update.call_args.kwargs["blocks"]
    assert not any(b["type"] == "actions" for b in blocks)


@freeze_time(NOW)
def test_skip_today_recovers_after_notion_outage(mocker):
    agent.notion.get_task.return_value = task()
    agent.notion.defer_task.side_effect = ntc.NotionTaskError("offline", code="transport_error")
    agent.STATE["timers"] = {"p1": {"channel": "C1", "thread_ts": "1.0"}}
    client = MagicMock()
    agent.on_skip_today(MagicMock(), body("skip_today"), client)
    assert "notification_skips" not in agent.STATE
    restart_state()
    ready_to_retry()
    agent.notion.defer_task.side_effect = None
    mocker.patch.object(agent, "_rerender_card")
    agent._flush_pending_writes(client)
    assert agent.STATE["notification_skips"]["p1"] == NOW.date().isoformat()
    assert not agent.STATE["pending_writes"]


def test_today_start_enforces_wip_and_owner_without_new_thread():
    agent.notion.get_task.return_value = task()
    agent.STATE["timers"] = {"p1": {"channel": "C1", "thread_ts": "1.0", "owner_user_id": "U1"}}
    client = MagicMock()
    agent.on_today_action(MagicMock(), body(), client)
    agent.notion.update_status.assert_called_once_with("p1", "In Progress")
    assert agent.STATE["timers"]["p1"]["state"] == "running"


def test_today_postpone_opens_original_conversation():
    agent.notion.get_task.return_value = task()
    agent.STATE["timers"] = {"p1": {"channel": "C_INBOX", "thread_ts": "1.0", "owner_user_id": "U1"}}
    client = MagicMock()
    agent.on_today_action(MagicMock(), body("today_postpone_task"), client)
    assert agent.STATE[agent._key("C_INBOX", "1.0")]["stage"] == "awaiting_postpone"
    assert client.chat_postMessage.call_args.kwargs["thread_ts"] == "1.0"


@pytest.mark.parametrize("level", ["off", "gentle"])
@freeze_time(NOW)
def test_disabled_chase_is_consumed_without_notion_or_slack(level, monkeypatch):
    monkeypatch.setattr(agent, "SETTINGS", settings(level))
    entry = dict(page_id="p1", channel="C1", thread_ts="1.0", kind="chase30", task_name="task")
    agent.STATE["reminders"] = {"r": entry}
    client = MagicMock()
    agent._process_reminder_entry(client, "r", entry, NOW)
    assert not agent.STATE["reminders"]
    agent.notion.get_task.assert_not_called()
    client.chat_postMessage.assert_not_called()
