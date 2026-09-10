"""Working hours and notification intensity; no environment or network access."""
from dataclasses import dataclass
from datetime import datetime, timedelta


def task_notification_blocks(page_id, task_name, kind="start_reminder"):
    labels = {"start_reminder": "着手予定を確認してください", "chase15": "着手予定から15分経過しました",
              "chase30": "着手予定から30分経過しました", "overdue": "期限を過ぎています"}
    blocks = [{"type": "section", "text": {"type": "plain_text",
               "text": f"{labels.get(kind, 'タスクを確認してください')} — {task_name}"[:2900]}}]
    if page_id:
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": label}, "action_id": action, "value": page_id}
            for label, action in [("▶ 着手", "today_start_task"), ("⏳ 延期", "today_postpone_task"), ("今日は見送り", "skip_today")]
        ]})
    return blocks


@dataclass(frozen=True)
class NotificationPolicy:
    start: str = "00:00"
    end: str = "00:00"
    weekdays: str = "0,1,2,3,4,5,6"
    level: str = "strict"

    def __post_init__(self):
        for value in (self.start, self.end):
            try:
                parsed = datetime.strptime(value, "%H:%M")
                if parsed.strftime("%H:%M") != value:
                    raise ValueError()
            except ValueError:
                raise ValueError("WORK_START / WORK_END must use HH:MM") from None
        try:
            days = {int(d.strip()) for d in self.weekdays.split(",")}
        except ValueError:
            days = set()
        if not days or not days <= set(range(7)):
            raise ValueError("WORK_DAYS must contain weekdays 0 (Monday) to 6 (Sunday)")
        if self.level not in {"off", "gentle", "standard", "strict"}:
            raise ValueError("NOTIFICATION_LEVEL must be off/gentle/standard/strict")

    def is_working(self, now: datetime) -> bool:
        days = {int(d.strip()) for d in self.weekdays.split(",")}
        clock = now.strftime("%H:%M")
        if self.start == self.end:
            return now.weekday() in days
        if self.start < self.end:
            return now.weekday() in days and self.start <= clock < self.end
        # Overnight shifts belong to the day on which they start.
        return ((now.weekday() in days and clock >= self.start) or
                ((now.weekday() - 1) % 7 in days and clock < self.end))

    def next_working(self, now: datetime) -> datetime:
        if self.is_working(now):
            return now
        candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(8 * 24 * 60):
            if self.is_working(candidate):
                return candidate
            candidate += timedelta(minutes=1)
        raise ValueError("No working time found")

    def allows(self, kind: str) -> bool:
        if self.level == "off":
            return False
        if kind in {"chase30", "overdue"}:
            return self.level == "strict"
        if kind in {"chase15", "long_break"}:
            return self.level in {"standard", "strict"}
        return True
