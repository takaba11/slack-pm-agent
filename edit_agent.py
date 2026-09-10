from pathlib import Path
p = Path(__file__).parent / 'agent.py'
s = p.read_text(encoding='utf-8')
def rep(old, new):
    global s
    assert old in s, old[:100]
    s = s.replace(old, new, 1)

rep('import functools', 'import functools\nimport copy\nfrom notification_policy import NotificationPolicy')
rep('    state_dir: str = "/app/data"', '''    work_start: str = "07:00"
    work_end: str = "23:00"
    work_days: str = "0,1,2,3,4,5,6"
    notification_level: str = "standard"
    state_dir: str = "/app/data"''')
rep('            state_dir=os.environ.get(', '''            work_start=os.environ.get("WORK_START", "07:00"),
            work_end=os.environ.get("WORK_END", "23:00"),
            work_days=os.environ.get("WORK_DAYS", "0,1,2,3,4,5,6"),
            notification_level=os.environ.get("NOTIFICATION_LEVEL", "standard"),
            state_dir=os.environ.get(''')
idx = s.index('def _report_notion_error(')
s = s[:idx] + '''def _notification_policy() -> NotificationPolicy:
    if SETTINGS is None:
        return NotificationPolicy()
    return NotificationPolicy(SETTINGS.work_start, SETTINGS.work_end,
                              SETTINGS.work_days, SETTINGS.notification_level)


def _durable_write(op, payload, channel, thread_ts, execute, extra=None):
    """Journal before I/O and retain it until local state AND Slack are finalized."""
    write_id = _pending_write_key(op, payload, channel, thread_ts)
    with state_lock():
        if write_id in STATE.get("pending_writes", {}):
            return _QUEUED
        _enqueue_pending_write(op, payload, channel, thread_ts,
                               RuntimeError("operation in progress"), extra=extra)
    try:
        result = execute()
    except NotionTaskError as exc:
        if _classify_notion_error(exc) == "queue":
            return _QUEUED
        with state_lock():
            entry = STATE.get("pending_writes", {}).pop(write_id, None)
            if entry:
                STATE.setdefault("failed_writes", {})[write_id] = {**entry, "last_error": str(exc)}
                _save_state(STATE)
        raise
    with state_lock():
        entry = STATE["pending_writes"][write_id]
        entry["notion_done"] = True
        if op == "create_task":
            entry["created_page_id"] = result
        _save_state(STATE)
    return result


def _finish_durable_write(op, payload, channel, thread_ts):
    with state_lock():
        STATE.get("pending_writes", {}).pop(_pending_write_key(op, payload, channel, thread_ts), None)
        _save_state(STATE)


def _finalize_local_write(op, payload, channel, thread_ts):
    page_id = payload.get("page_id")
    done = op == "complete_task" or (op == "update_status" and payload.get("status") == STATUS_DONE)
    deferred = op == "defer_task"
    if not page_id or not (done or deferred):
        return
    # Use the original click time, never the recovery time, to stop the timer.
    stopped_at = _parse_iso_safe(payload.get("end_time") or payload.get("completed_at"))
    stopped_at = stopped_at or datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        if timer and timer.get("state") not in ("done", "abandoned"):
            (_timer_complete if done else _timer_abandon)(timer, stopped_at)
        STATE[_key(channel, thread_ts)] = {
            "stage": "completed" if done else "active", "page_id": page_id, "updated_at": _iso_now(),
        }
        if deferred:
            STATE.setdefault("notification_skips", {})[page_id] = payload["skip_date"]
        reminders = STATE.get("reminders", {})
        for job_id in list(reminders):
            if reminders[job_id].get("page_id") == page_id:
                reminders.pop(job_id)
        _save_state(STATE)


''' + s[idx:]
rep('        extra = {"status": payload["status"]} if payload.get("status") else {}', '''        extra = {"status": payload["status"]} if payload.get("status") else {}
        if payload.get("request_id"):
            extra["request_id"] = payload["request_id"]''')
rep('    if op == "update_status":\n', '    if op == "defer_task":\n        notion.defer_task(payload["page_id"])\n        return None\n    if op == "update_status":\n')
# Recover registration before posting, and preserve running timers and card identities.
rep('        posted = client.chat_postMessage(\n            channel=channel,\n            thread_ts=thread_ts,\n            text=f"✅ 復旧しました。', '''        with state_lock():
            timer = STATE.setdefault("timers", {}).setdefault(page_id, {})
            timer.update(owner_user_id=payload.get("slack_user_id"), channel=channel,
                         thread_ts=thread_ts, task_name=payload["task_name"])
            if payload.get("status") == STATUS_IN_PROGRESS and not timer.get("state"):
                _timer_start(timer, _parse_iso_safe(payload["scheduled_start"]))
            STATE[_key(channel, thread_ts)] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
            _save_state(STATE)
        if timer.get("message_ts"):
            client.chat_update(channel=channel, ts=timer["message_ts"], text="タスクを復旧しました。",
                               blocks=build_task_card(page_id, task, timer_state=timer.get("state"), timer_entry=timer))
            posted = {"ts": timer["message_ts"]}
        else:
            posted = client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"✅ 復旧しました。''')
rep('blocks=build_task_card(page_id, task, timer_state=None),', 'blocks=build_task_card(page_id, task, timer_state=timer.get("state"), timer_entry=timer),')
rep('            STATE.setdefault("timers", {})[page_id] = {\n                "state": None,', '            STATE.setdefault("timers", {}).setdefault(page_id, {}).update({')
rep('                "message_ts": posted["ts"],\n                "task_name": payload["task_name"],\n            }', '                "message_ts": posted["ts"],\n                "task_name": payload["task_name"],\n            })')
rep('        elif payload.get("scheduled_start"):', '        elif payload.get("scheduled_start") and payload.get("status") != STATUS_IN_PROGRESS:')
rep('    else:\n        client.chat_postMessage(\n            channel=channel,\n            thread_ts=thread_ts,\n            text=f"✅ 復旧しました。Notion', '''    else:
        _finalize_local_write(op, payload, channel, thread_ts)
        if payload.get("page_id"):
            _rerender_card(client, payload["page_id"])
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"✅ 復旧しました。Notion''')
rep('pending_snapshot = list(STATE.get("pending_writes", {}).items())', 'pending_snapshot = copy.deepcopy(list(STATE.get("pending_writes", {}).items()))')
rep('            if checkpointed_page_id:\n                result = checkpointed_page_id', '            if checkpointed_page_id or entry.get("notion_done"):\n                result = checkpointed_page_id')
rep('                if op == "create_task":\n                    with state_lock():\n                        current = STATE.get("pending_writes", {}).get(write_id)\n                        if current is not None:\n                            current["created_page_id"] = result\n                            _save_state(STATE)', '''                with state_lock():
                    current = STATE.get("pending_writes", {}).get(write_id)
                    if current is not None and current.get("generation", 0) == entry.get("generation", 0):
                        current["notion_done"] = True
                        if op == "create_task":
                            current["created_page_id"] = result
                        _save_state(STATE)''')
rep('entry_snapshot = STATE.get("pending_writes", {}).pop(write_id, None)', 'entry_snapshot = copy.deepcopy(STATE.get("pending_writes", {}).get(write_id))')
rep('                reminder_job_id=entry_snapshot.get("reminder_job_id"),\n            )\n        except Exception:', '''                reminder_job_id=entry_snapshot.get("reminder_job_id"),
            )
            with state_lock():
                current = STATE.get("pending_writes", {}).get(write_id)
                if current is not None and current.get("generation", 0) == entry.get("generation", 0):
                    STATE["pending_writes"].pop(write_id, None)
                    _save_state(STATE)
        except Exception:''')
# Direct registration gets the same durable checkpoint as queued registration.
start = s.index('def _register_new_task(')
end = s.index('def handle_bottleneck_reply', start)
part = s[start:end]
part = part.replace('    payload = {', '''    with state_lock():
        existing = STATE.get(key, {})
        if existing.get("stage") in {"active", "completed"} and existing.get("page_id"):
            return
    payload = {
        "request_id": f"{channel}:{thread_ts}",''', 1)
part = part.replace('page_id = _write_or_queue(', 'page_id = _durable_write(', 1)
# Persist the active state before Slack so additional messages cannot register it again.
part = part.replace('    posted = client.chat_postMessage(', '''    with state_lock():
        STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
        STATE.setdefault("timers", {})[page_id] = {
            **timer_preview, "owner_user_id": user_id, "channel": channel,
            "thread_ts": thread_ts, "task_name": pending_task["task_name"],
        }
        _save_state(STATE)
    posted = client.chat_postMessage(''', 1)
part += '    _finish_durable_write("create_task", payload, channel, thread_ts)\n\n\n'
s = s[:start] + part + s[end:]
# Direct completion likewise leaves the journal available on any Slack failure.
start = s.index('def _complete_task_flow(')
end = s.index('@_safe_button_handler\ndef on_complete', start)
part = s[start:end]
part = part.replace('    try:\n        result = _write_or_queue(op, payload, channel, thread_ts, execute)',
                    '    payload["completed_at"] = now.isoformat()\n    try:\n        result = _durable_write(op, payload, channel, thread_ts, execute)')
part = part.replace('    # ここまで来たら書き込みは確定成功。', '    _finalize_local_write(op, payload, channel, thread_ts)\n\n    # ここまで来たら書き込みは確定成功。')
part += '    _finish_durable_write(op, payload, channel, thread_ts)\n\n\n'
s = s[:start] + part + s[end:]
# Policy validation is before I/O. Schema validation is before any scheduled work.
rep('    SETTINGS = settings', '''    NotificationPolicy(settings.work_start, settings.work_end, settings.work_days, settings.notification_level)
    SETTINGS = settings''')
rep('    notion.validate_schema()', '    notion.validate_schema(strict=True)')
rep('        timezone=TIMEZONE,\n    )\n    sched.add_job(', '''        timezone=TIMEZONE,
        notification_policy=_notification_policy(),
        skip_task=lambda page_id: STATE.get("notification_skips", {}).get(page_id) == datetime.now(ZoneInfo(TIMEZONE)).date().isoformat(),
    )
    sched.add_job(''')
p.write_text(s, encoding='utf-8')
