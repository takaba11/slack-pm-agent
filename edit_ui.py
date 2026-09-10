from pathlib import Path
p = Path(__file__).parent / 'agent.py'
s = p.read_text(encoding='utf-8')
def rep(old, new):
    global s
    assert old in s, old[:80]
    s = s.replace(old, new, 1)

rep('from notification_policy import NotificationPolicy', 'from notification_policy import NotificationPolicy, task_notification_blocks')
rep('    kind = entry.get("kind")\n', '''    kind = entry.get("kind")
    policy = _notification_policy()
    with state_lock():
        skip_date = STATE.get("notification_skips", {}).get(page_id)
    if not policy.allows(kind) or skip_date == now.date().isoformat():
        with state_lock():
            STATE.get("reminders", {}).pop(job_id, None)
            _save_state(STATE)
        return
    if not policy.is_working(now):
        with state_lock():
            if job_id in STATE.get("reminders", {}):
                STATE["reminders"][job_id]["run_at"] = policy.next_working(now).isoformat()
                _save_state(STATE)
        return
''')
rep('            for chase_kind, minutes in _CHASE_ESCALATION_MINUTES.items():', '''            for chase_kind, minutes in _CHASE_ESCALATION_MINUTES.items():
                if not policy.allows(chase_kind):
                    continue''')
# Add actions to each reminder, without changing the fallback text for accessibility.
start = s.index('def _process_reminder_entry(')
end = s.index('# G-2:', start)
part = s[start:end]
part = part.replace('thread_ts=thread_ts,\n', 'thread_ts=thread_ts,\n                blocks=task_notification_blocks(page_id, task_name, kind) if page_id else None,\n')
s = s[:start] + part + s[end:]
rep('def _check_long_breaks(client) -> None:\n', '''def _check_long_breaks(client) -> None:
    policy = _notification_policy()
    if not policy.allows("long_break") or not policy.is_working(datetime.now(ZoneInfo(TIMEZONE))):
        return
''')
rep('    page_id = body["actions"][0]["value"]\n    channel = body["channel"]["id"]', '''    page_id = body["actions"][0]["value"]
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id, {})
        if timer.get("channel") and timer.get("thread_ts"):
            return page_id, timer["channel"], timer["thread_ts"]
    channel = body["channel"]["id"]''')
idx = s.index('# ---------------------------------------------------------------------------\n# Entrypoint')
s = s[:idx] + '''# Today's overview uses the same guarded handlers as the original task cards.
_TODAY_PAGE_SIZE = 8


def _today_blocks(user_id, offset=0):
    tasks = notion.get_today_tasks(user_id)
    tasks = sorted(tasks, key=lambda t: (t.get("status") != STATUS_IN_PROGRESS,
                                        t.get("due_date") or "9999", t.get("scheduled_start") or "9999", t["id"]))
    offset = max(0, min(offset, ((len(tasks) - 1) // _TODAY_PAGE_SIZE) * _TODAY_PAGE_SIZE))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
               f"*今日のタスク* — {len(tasks)}件（本日期限・期限超過・本日予定・作業中）"}}]
    for task in tasks[offset:offset + _TODAY_PAGE_SIZE]:
        with state_lock():
            timer = STATE.get("timers", {}).get(task["id"], {})
        state = timer.get("state")
        if task["status"] in {STATUS_READY, STATUS_BLOCKED, STATUS_DEFERRED} and state in {"running", "paused"}:
            state = None
        title = str(task.get("task_name") or "(無題)").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:200]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text":
            f"*{title}*\\n{task['status']} / 期限: {task.get('due_date') or '未設定'} / "
            f"予定: {task.get('scheduled_start') or '未設定'} / 見積: {task.get('estimated_mins') or '?'}分"}})
        actions = _card_action_elements(task["id"], state)
        for action in actions:
            action["action_id"] = "today_" + action["action_id"]
        if actions:
            blocks.append({"type": "actions", "elements": actions})
    if not tasks:
        blocks.append({"type": "section", "text": {"type": "plain_text", "text": "今日の対象タスクはありません。/task で登録できます。"}})
    nav = []
    if offset:
        nav.append(_card_button("前へ", "today_page", str(max(0, offset - _TODAY_PAGE_SIZE))))
    if offset + _TODAY_PAGE_SIZE < len(tasks):
        nav.append(_card_button("次へ", "today_page", str(offset + _TODAY_PAGE_SIZE)))
    nav.append(_card_button("更新", "today_page", str(offset)))
    blocks.append({"type": "actions", "elements": nav})
    return blocks


def on_today_command(ack, body, client):
    ack()
    try:
        blocks = _today_blocks(body["user_id"])
        client.chat_postEphemeral(channel=body["channel_id"], user=body["user_id"], text="今日のタスク", blocks=blocks)
    except Exception:
        logger.exception("/today failed")
        client.chat_postEphemeral(channel=body["channel_id"], user=body["user_id"], text="一覧を取得できませんでした。少し待って /today を再実行してください。")


def on_today_page(ack, body, client, respond):
    ack()
    try:
        blocks = _today_blocks(body["user"]["id"], int(body["actions"][0]["value"]))
        respond(text="今日のタスク", blocks=blocks, replace_original=True, response_type="ephemeral")
    except Exception:
        logger.exception("today pagination failed")
        client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"], text="一覧を更新できませんでした。/today で再取得してください。")


def _ensure_task_thread(client, body):
    """Create a real inbox anchor when operating a task that has no local card."""
    page_id = body["actions"][0]["value"]
    task = notion.get_task(page_id)
    if task.get("slack_user") != body["user"]["id"]:
        client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"],
                                  text="このタスクの操作は登録者本人のみ可能です。")
        return False
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id, {})
    if timer.get("thread_ts") and timer.get("channel"):
        return True
    posted = client.chat_postMessage(channel=CHANNEL_INBOX_ID, text=f"タスク操作: {task['task_name']}")
    with state_lock():
        timer = STATE.setdefault("timers", {}).setdefault(page_id, {})
        timer.update(channel=CHANNEL_INBOX_ID, thread_ts=posted["ts"], owner_user_id=task["slack_user"], task_name=task["task_name"])
        STATE[_key(CHANNEL_INBOX_ID, posted["ts"])] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
        _save_state(STATE)
    return True


def on_today_action(ack, body, client):
    ack()
    try:
        if not _ensure_task_thread(client, body):
            return
        action = body["actions"][0]["action_id"].removeprefix("today_")
        handlers = {"start_task": on_start, "pause_task": on_pause, "resume_task": on_resume,
                    "complete_task": on_complete, "consult_task": on_consult, "postpone_task": on_postpone}
        handlers[action](lambda **kwargs: None, body, client)
    except Exception:
        logger.exception("today action failed")
        client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"], text="操作を完了できませんでした。/today で現在の状態を確認してください。")


@_safe_button_handler
def on_skip_today(ack, body, client):
    ack()
    if not _ensure_task_thread(client, body):
        return
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "skip_today") is None:
        return
    now = datetime.now(ZoneInfo(TIMEZONE))
    payload = {"page_id": page_id, "completed_at": now.isoformat(), "skip_date": now.date().isoformat()}
    try:
        result = _durable_write("defer_task", payload, channel, thread_ts, lambda: notion.defer_task(page_id))
    except NotionTaskError as exc:
        _report_notion_error(client, channel, thread_ts, _key(channel, thread_ts), exc)
        return
    if result is _QUEUED:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
        return
    _finalize_local_write("defer_task", payload, channel, thread_ts)
    client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                           text="今日は見送ります。開始予定を解除し、本日の督促を停止しました。締切は維持します。再開するときは /today または元のカードから着手できます。")
    _rerender_card(client, page_id)
    _finish_durable_write("defer_task", payload, channel, thread_ts)


''' + s[idx:]
rep('    ("command", "/task", on_task_command),', '''    ("command", "/task", on_task_command),
    ("command", "/today", on_today_command),
    ("action", "today_page", on_today_page),
    ("action", "today_start_task", on_today_action),
    ("action", "today_pause_task", on_today_action),
    ("action", "today_resume_task", on_today_action),
    ("action", "today_complete_task", on_today_action),
    ("action", "today_consult_task", on_today_action),
    ("action", "today_postpone_task", on_today_action),
    ("action", "skip_today", on_skip_today),''')
p.write_text(s, encoding='utf-8')
