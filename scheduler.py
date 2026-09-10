"""APScheduler jobs for the strict-PM Slack agent.

- 07:30 daily: post today's due tasks to #daily-standup and demand a
  commitment declaration.
- 22:00 daily: post today's completion rate to #daily-standup and
  interrogate any incomplete task.
- every 15 min: sweep for overdue, unfinished tasks, flip them to
  `Blocked`, and warn in #alerts.
"""

import logging
from datetime import datetime
from notification_policy import NotificationPolicy, task_notification_blocks
from typing import Optional
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_ERROR
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from notion_task_client import NotionTaskClient, STATUS_BLOCKED, STATUS_DONE

logger = logging.getLogger(__name__)


def block_task(
    notion: NotionTaskClient, client, channel_alerts: str, page_id: str, reason: str,
    task_name: Optional[str] = None,
    notify: bool = True,
) -> bool:
    """タスクをBlocked化する共通ヘルパ(C-5)。既にBlockedなら何もせずFalseを返す。
    新規にBlocked化した場合のみ#alertsに投稿しTrueを返す。
    _patrol_overdue / 3-1-Aの+30分エスカレーション / タイマー放置GCの3箇所から呼び、
    同一タスクへの二重アラートを防ぐ。"""
    try:
        current_status = notion.get_task(page_id)["status"]
    except Exception:
        logger.exception("block_task: 現在ステータスの確認に失敗しました (page_id=%s)", page_id)
        return False
    if current_status == STATUS_BLOCKED:
        return False
    if current_status == STATUS_DONE:
        # G-8: Doneは恒久的な終端(_validate_transitionの先頭ガードと同じ原則)。
        # 放置GCがスナップショットを取ってからblock_taskを呼ぶまでの間にユーザーが
        # [完了]を押すと、実績付きの完了済みタスクがBlockedで上書きされ、
        # #alertsに「Blockedに変更しました」と誤報された上、Notionのステータスを
        # 戻す処理がどこにも無いため毎日の巡回に現れ続けていた。
        logger.info("block_task: 既に完了済みのためBlocked化をスキップします (page_id=%s)", page_id)
        return False
    try:
        notion.update_status(page_id, STATUS_BLOCKED)
    except Exception:
        logger.exception("block_task: Blocked化に失敗しました (page_id=%s)", page_id)
        return False
    name = task_name or "(不明なタスク)"
    if notify:
        client.chat_postMessage(
            channel=channel_alerts,
            text=f"🚨 「{name}」を`Blocked`に変更しました。理由: {reason}",
            blocks=task_notification_blocks(page_id, name, "overdue"),
        )
    return True


def _morning_standup(client, notion: NotionTaskClient, channel: str) -> None:
    tasks = notion.get_tasks_due_today()
    if not tasks:
        client.chat_postMessage(
            channel=channel,
            text=(
                "*📅 本日のタスク確認*\n"
                "本日期日のタスクはNotion上に登録されていません。"
                "本当にタスクがないのか、登録漏れがないか今すぐ確認してください。"
            ),
        )
        return

    lines = ["*📅 本日期日のタスク一覧*"]
    for t in tasks:
        lines.append(
            f"• *{t['task_name']}*  [優先度: {t['priority'] or '未設定'} / "
            f"見積: {t['estimated_mins'] or '?'}分]\n"
            f"   最初の一歩: {t['micro_action'] or '(未設定)'}"
        )
    lines.append(
        "\n上記すべてを本日中に完了させることを、このスレッドで"
        "「宣言します」と明記してコメントしてください。"
        "宣言がない場合、未着手とみなし追及します。"
    )
    client.chat_postMessage(channel=channel, text="\n".join(lines))


def _evening_standup(client, notion: NotionTaskClient, channel: str) -> None:
    stats = notion.get_today_stats()
    if stats["total"] == 0:
        client.chat_postMessage(
            channel=channel,
            text="*📊 本日の消化率報告*\n本日期日のタスクはありませんでした。",
        )
        return

    header = (
        f"*📊 本日の消化率報告*\n"
        f"完了: {stats['done']} / {stats['total']}(消化率: {stats['rate']}%)"
    )

    if not stats["incomplete"]:
        client.chat_postMessage(
            channel=channel, text=header + "\n全タスク完了。今日は合格です。"
        )
        return

    lines = [header, "\n*未達タスクについて、今すぐ理由を報告してください:*"]
    for t in stats["incomplete"]:
        lines.append(f"• *{t['task_name']}* — なぜ完了しなかったのか？")
    client.chat_postMessage(channel=channel, text="\n".join(lines))


def _patrol_overdue(client, notion: NotionTaskClient, channel: str, skip_task=None) -> None:
    overdue = notion.get_overdue_open_tasks()
    for t in overdue:
        if skip_task and skip_task(t["id"]):
            continue
        if block_task(notion, client, channel, t["id"], "期限超過", t.get("task_name")):
            client.chat_postMessage(
                channel=channel,
                text=(
                    f"担当者は直ちに状況を #inbox に報告してください。"
                    f"(対象: 「{t['task_name']}」 期限: {t['due_date']}, 優先度: {t['priority'] or '未設定'})"
                ),
            )


def start(client, notion: NotionTaskClient, channel_standup: str, channel_alerts: str,
          timezone: str = "Asia/Tokyo", notification_policy=None, skip_task=None) -> BackgroundScheduler:
    tz = ZoneInfo(timezone)
    policy = notification_policy or NotificationPolicy()
    scheduler = BackgroundScheduler(timezone=tz)

    def run_if_allowed(kind, callback):
        if policy.allows(kind) and policy.is_working(datetime.now(tz)):
            callback()

    def _on_job_error(event) -> None:
        logger.error(
            "スケジュールジョブでエラーが発生しました (job_id=%s): %s",
            event.job_id,
            event.exception,
            exc_info=(type(event.exception), event.exception, event.traceback),
        )
        try:
            client.chat_postMessage(
                channel=channel_alerts,
                text=f"🚨 スケジュールジョブ `{event.job_id}` で例外が発生しました: {event.exception}",
            )
        except Exception:
            logger.exception("ジョブエラー通知の送信自体に失敗しました")

    scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)

    scheduler.add_job(
        lambda: run_if_allowed("daily", lambda: _morning_standup(client, notion, channel_standup)),
        CronTrigger(hour=7, minute=30, timezone=tz),
        id="morning_standup",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        lambda: run_if_allowed("daily", lambda: _evening_standup(client, notion, channel_standup)),
        CronTrigger(hour=22, minute=0, timezone=tz),
        id="evening_standup",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        lambda: run_if_allowed("overdue", lambda: _patrol_overdue(client, notion, channel_alerts, skip_task)),
        IntervalTrigger(minutes=15),
        id="patrol_overdue",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )

    scheduler.start()
    return scheduler
