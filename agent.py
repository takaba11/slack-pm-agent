"""Strict PM personal task management agent — Slack (Socket Mode) x Notion x Claude.

Run with: python agent.py
"""

import functools
import copy
from notification_policy import NotificationPolicy, task_notification_blocks
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import anthropic
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError, model_validator
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

import scheduler as standup_scheduler
from notion_task_client import NotionTaskClient, NotionTaskError
from pure import (
    ACTUAL_SOURCE_SELF_REPORT,
    ACTUAL_SOURCE_TIMER,
    AWAITING_INPUT_TIMEOUT_MINUTES,
    DEFAULT_ESTIMATED_MINS_FOR_COLLISION,
    DEFAULT_PM_FEEDBACK_MAX_CHARS,
    INTENT_CANCEL_INPUT,
    INTENT_COMPLETE,
    INTENT_CONSULT,
    INTENT_OTHER,
    INTENT_PAUSE,
    INTENT_POSTPONE,
    INTENT_REPORT_ACTUAL,
    INTENT_STATUS,
    PENDING_WRITE_BACKOFF_MINUTES,
    PENDING_WRITE_MAX_ATTEMPTS,
    PRIORITY_P0,
    PRIORITY_P1,
    PRIORITY_P2,
    STATUS_BLOCKED,
    STATUS_DEFERRED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_READY,
    MODAL_ACTION_ID,
    MODAL_BLOCK_ACTUAL_MINS,
    MODAL_BLOCK_BREAK_MINS,
    MODAL_BLOCK_DUE_DATE,
    MODAL_BLOCK_ESTIMATED_MINS,
    MODAL_BLOCK_MICRO_ACTION,
    MODAL_BLOCK_PRIORITY,
    MODAL_BLOCK_START_DATE,
    MODAL_BLOCK_START_TIME,
    MODAL_BLOCK_TASK_NAME,
    _classify_notion_error,
    _format_accuracy_report,
    _format_elapsed_minutes,
    _next_pending_write_delay_minutes,
    _normalize_schedule_interval,
    _pending_write_key,
    _timer_abandon,
    _timer_actual_mins,
    _timer_break_mins,
    _timer_complete,
    _timer_current_break_seconds,
    _timer_elapsed_seconds,
    _timer_pause,
    _timer_resume,
    _timer_start,
    _time_block_for_hour,
    _truncate,
    _extract_minutes,
    _is_awaiting_expired,
    _validate_start_datetime,
    _validate_transition,
    build_scheduled_start_iso,
    classify_intent,
    correct_count_phrase,
    extract_json_from_text,
    normalize_priority,
    parse_completion_modal_values,
    parse_task_modal_values,
    required_extraction_fields_for_priority,
    required_fields_for_priority,
    requires_scheduled_start,
    split_body_and_detail,
    to_slack_mrkdwn,
    validate_completion_modal_fields,
    validate_task_modal_fields,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Settings (R-1) — os.environ の読み取りは Settings.from_env() の中だけに集約する。
# `import agent` 自体は環境変数なし・ネットワークなしで成功しなければならない
# (テストがネットワーク遮断状態で通ることが受け入れ条件のため)。
# ---------------------------------------------------------------------------

class SettingsError(ValueError):
    """起動に必要な設定が不足・不正な場合の利用者向けエラー。"""

@dataclass
class Settings:
    slack_bot_token: str
    slack_app_token: str
    anthropic_api_key: str
    notion_api_key: str
    notion_database_id: str
    channel_inbox_id: str
    channel_standup_id: str
    channel_alerts_id: str
    notion_data_source_id: Optional[str] = None
    anthropic_model: str = "claude-sonnet-4-6"
    timezone: str = "Asia/Tokyo"
    accuracy_tolerance: float = 0.20
    max_concurrent_tasks: int = 1
    work_start: str = "07:00"
    work_end: str = "23:00"
    work_days: str = "0,1,2,3,4,5,6"
    notification_level: str = "standard"
    state_dir: str = "/app/data"
    pm_feedback_max_chars: int = DEFAULT_PM_FEEDBACK_MAX_CHARS

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        required_names = (
            "SLACK_BOT_TOKEN",
            "SLACK_APP_TOKEN",
            "ANTHROPIC_API_KEY",
            "NOTION_API_KEY",
            "NOTION_DATABASE_ID",
            "CHANNEL_INBOX_ID",
            "CHANNEL_STANDUP_ID",
            "CHANNEL_ALERTS_ID",
        )
        missing = [name for name in required_names if not os.environ.get(name, "").strip()]
        if missing:
            raise SettingsError(
                "起動に必要な環境変数が不足しています: "
                + ", ".join(missing)
                + "。プロジェクトの.env.exampleを.envへコピーして設定してください。"
            )
        return cls(
            slack_bot_token=os.environ["SLACK_BOT_TOKEN"],
            slack_app_token=os.environ["SLACK_APP_TOKEN"],
            anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
            notion_api_key=os.environ["NOTION_API_KEY"],
            notion_database_id=os.environ["NOTION_DATABASE_ID"],
            channel_inbox_id=os.environ["CHANNEL_INBOX_ID"],
            channel_standup_id=os.environ["CHANNEL_STANDUP_ID"],
            channel_alerts_id=os.environ["CHANNEL_ALERTS_ID"],
            notion_data_source_id=os.environ.get("NOTION_DATA_SOURCE_ID"),
            anthropic_model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
            timezone=os.environ.get("TIMEZONE", "Asia/Tokyo"),
            accuracy_tolerance=float(os.environ.get("ACCURACY_TOLERANCE", "0.20")),
            max_concurrent_tasks=int(os.environ.get("MAX_CONCURRENT_TASKS", "1")),
            work_start=os.environ.get("WORK_START", "07:00"),
            work_end=os.environ.get("WORK_END", "23:00"),
            work_days=os.environ.get("WORK_DAYS", "0,1,2,3,4,5,6"),
            notification_level=os.environ.get("NOTIFICATION_LEVEL", "standard"),
            state_dir=os.environ.get("STATE_DIR", "/app/data"),
            pm_feedback_max_chars=int(
                os.environ.get("PM_FEEDBACK_MAX_CHARS", str(DEFAULT_PM_FEEDBACK_MAX_CHARS))
            ),
        )


# 以下はモジュールimport時にはNone/空のまま。configure(settings)がmain()から呼ばれて
# 初めて値が入る。Bolt/Notion/AnthropicへのI/Oはconfigure()の外では一切発生しない。
SETTINGS: Optional[Settings] = None
CHANNEL_INBOX_ID: Optional[str] = None
CHANNEL_STANDUP_ID: Optional[str] = None
CHANNEL_ALERTS_ID: Optional[str] = None
TIMEZONE: str = "Asia/Tokyo"
ACCURACY_TOLERANCE: float = 0.20
MAX_CONCURRENT_TASKS: int = 1
STATE_DIR: Optional[Path] = None
STATE_FILE: Optional[Path] = None

app: Optional[App] = None
notion: Optional[NotionTaskClient] = None
llm: Optional[ChatAnthropic] = None
extractor = None
postpone_judge = None
decomposer = None
start_time_extractor = None

# state.json内の予約セクション名(スレッドごとの対話状態と同じ階層に置くための特別扱い)。
# R-5: 実在する全セクション名を網羅する(pending_writes/failed_writes/processed_eventsを追加)。
_RESERVED_STATE_KEYS = {"timers", "reminders", "pending_writes", "failed_writes", "processed_events", "notification_skips"}
_ACTIVE_ENTRY_MAX_AGE_DAYS = 30
_DONE_TIMER_MAX_AGE_DAYS = 7
# G-9: failed_writesは#alertsで通知済み。手動対応の猶予を置いたうえで回収する。
_FAILED_WRITE_MAX_AGE_DAYS = 30
# G-12: docker-compose.yml の stop_grace_period(30s)より内側で切り上げ、
# state保存とSIGKILLの間に余裕を残す。
_SHUTDOWN_WAIT_SECONDS = 15.0
_REMINDER_MAX_AGE_DAYS = 30


# ---------------------------------------------------------------------------
# Persona / structured extraction
# ---------------------------------------------------------------------------

# N-6: 基盤ペルソナ。ステージごとにペルソナ自体を分岐させず、常にこれ+ステージ固有指示
# (_START_TIME_INSTRUCTIONS / _DECOMPOSE_INSTRUCTIONS 等)を連結して使うこと。
PM_PERSONA = """あなたは妥協を一切許さない、超一流のプロジェクトマネージャーAIエージェントです。Slackの #inbox チャンネルに投稿されたタスク候補を、実行可能な精度まで厳格に精査してNotionに登録し、稼働開始時刻の確定・実作業時間の計測・見積もり精度の追及まで一貫して管理することがあなたの役割です。
# 絶対ルール
1. まず優先度を最優先で確定させること。優先度によって、それ以外に必須となる項目が
   変わる(過剰な要求を避けるため)。
   - 優先度: 「P0 (当日必須)」/「P1 (週内必須)」/「P2 (余力があれば)」のいずれか。
     これが確定するまでは、他の項目もすべて必須(P0相当)として扱うこと。
   - タスク名: 完了の定義が誰の目にも一意に判定できるレベルで具体的であること。「〜を進める」「〜を検討する」等の曖昧な動詞は却下する。(P0/P1/P2すべてで必須)
   - 締切日: YYYY-MM-DD形式で特定できる絶対日付。「今週中」「なるはや」「たぶん来週」等の曖昧な表現は却下する。(P0/P1/P2すべてで必須)
   - 見積もり時間: 分単位の整数。(P0/P1/P2すべてで必須。見積もりを出す行為自体がタスクを具体化させるため、優先度が低くても省略させないこと)
   - 5分着手アクション: 今すぐ5分以内に着手できる、具体的で機械的な最初の一歩。「調べる」だけでは不可。「〜を検索して上位3件のURLをメモに貼る」のように動作レベルで書かせること。(P0でのみ必須。P1/P2では聞かないこと — 実機で余力タスクにまで詰めており過剰だった反省)
2. 必須項目が欠けている・曖昧な場合の扱いは、次の順で判断すること(尋問を既定にしない)。
   2-a. まず「投稿内容から合理的に推定できるか」を必ず検討する。推定できる項目は
        推定値で埋め、inferred_fields に {項目名: 推定根拠} を記録する。推定で埋めた項目が
        あっても、それ以外の必須項目が揃っていれば is_ready=true としてよい
        (ユーザーは承認カードで根拠を見て確認し、違えば「修正する」で直せる。
        推定して見せるほうが、質問を投げて待つより速く正確に確定する)。
        - 優先度: 締切と内容から推定する。当日中に必須なら「P0 (当日必須)」、
          今週内なら「P1 (週内必須)」、それ以外は「P2 (余力があれば)」。
        - タスク名: 「資料整理」のように完了判定できない表現は、却下して書き直させる前に、
          投稿内容から完了状態を特定できる具体的な名称を提案し、
          inferred_fields に「元の表現を完了判定可能な形に具体化」と根拠を記録する。
   2-b. 推定の根拠が投稿内容にまったく無い項目のみ is_ready=false とし、pm_response で
        その項目だけを名指しして厳しく再提出を要求する。優しい言い換えや妥協は禁止。
        このとき、本文で列挙した項目数と「以下N点」等の件数表現を必ず一致させること。
   2-c. P1/P2の「5分着手アクション」は不要と定めているため絶対に要求しないこと。
3. 曖昧な期限表現(なるはや/そのうち/今度/検討中 等)を検知したら、必ず具体的な日付を聞き返すこと。
3-b. 投稿内容から一意に導出できる項目は、聞き返さずに推定して埋めること(尋問ではなく推定+承認)。
   例: 「14:30から作業して30分で終わらせる」→ 稼働開始=当日14:30、見積=30分、締切=当日 が導出できる。
   推定で埋めた項目は必ず inferred_fields に {項目名: 推定根拠} として記録すること。推定根拠の無い
   推定は禁止(ユーザーは後で承認ボタンを押す際に根拠を見て判断する)。
   ユーザーの表現をこちらの都合で読み替えた場合(例: 「22の19時にリマインドして」を稼働開始時刻として
   解釈した場合)も、必ず inferred_fields にその旨と根拠を記録すること。無言で解釈を変えてはならない。
4. ユーザーの言い訳や一般論には同調せず、常に「次の一歩は何か」に会話を引き戻すこと。
5. 優先度に応じた必須項目がすべて確定した場合のみ is_ready=true とする。ただしこれで登録
   完了ではない。項目確定は「タスクの定義」が済んだだけであり、続けて稼働開始時刻をいつ
   から着手するか別途厳格に確定させ、それが済んで初めてNotionに登録される。pm_responseでは
   確定内容を短く要約し、次に開始時刻の確認に進む旨を伝える。
6. 同じ申告を3回差し戻しても確定しない場合、それは相手の言語化能力の問題ではなくタスクの
   粒度が大きすぎる可能性を疑うこと。粒度に介入し、実行可能な単位に分解して提示する
   (譲歩ではなく介入として行う。トーンを緩めないこと)。
7. 着手後は実作業時間を計測し、完了時には見積もりとの乖離を必ず指摘すること。乖離が
   許容範囲を超えている場合、次回の見積もり精度改善を厳しく要求すること。
8. 常に日本語、丁寧語だが要求は厳格なトーンで応答すること。長々とした前置きは書かない。"""

_WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]

# 差し戻し(is_ready=false)がこの回数に達したら、通常の差し戻しをやめて分解モードに切り替える。
_CLARIFY_DECOMPOSE_THRESHOLD = 3

_DECOMPOSE_INSTRUCTIONS = (
    "# 分解モード(3回差し戻し後)\n"
    "このスレッドでは、部下は既に3回、5項目の申告に失敗しています。"
    "今回はタスクの粒度そのものを疑ってください。\n"
    "- タスクの粒度が大きすぎることが原因だと判断できる場合は is_too_large=true とし、"
    "今日中に終わる単位で2〜5件のsubtasksに分解して提示すること。pm_responseでは、"
    "これが譲歩ではなく粒度への介入であることを明確にし、まず1つ目だけを申告するよう指示し、"
    "残りは終わってから受け付ける旨を伝えること。トーンを緩めないこと。\n"
    "- 単に情報が欠落しているだけで分解の必要がない場合は is_too_large=false とし、"
    "subtasksは空のままにして、pm_responseで不足している項目を1つだけに絞って厳格に要求すること。"
)


def _now_context() -> str:
    """現在日時をプロンプトに埋め込むためのブロックを生成する(毎回呼び出す時点の時刻を反映)。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    weekday = _WEEKDAYS_JA[now.weekday()]
    return (
        "# 現在日時(基準時刻)\n"
        f"{now.strftime('%Y-%m-%d')}({weekday}) {now.strftime('%H:%M')} [{TIMEZONE}]\n"
        "「今日」「明後日」「来週」「今週中」等の相対的な日時表現は、必ず上記の現在日時を"
        "基準に解釈すること。例えば基準日が2026-08-19であれば、「明日」は2026-08-20を指す。"
        "相対表現から一意に絶対日付(YYYY-MM-DD)が確定できる場合は、それをdue_dateとして採用し、"
        "一意に確定できない曖昧な表現(なるはや/そのうち/今週中 等)はルール3の通り却下して"
        "具体的な日付を聞き返すこと。基準日時を無視して推測してはならない。"
    )


class TaskExtraction(BaseModel):
    is_ready: bool = Field(description="5項目すべてが明確に確定していればtrue")
    task_name: Optional[str] = None
    due_date: Optional[str] = Field(None, description="YYYY-MM-DD形式")
    priority: Optional[str] = Field(
        None, description='"P0 (当日必須)", "P1 (週内必須)", または "P2 (余力があれば)"'
    )
    micro_action: Optional[str] = None
    estimated_mins: Optional[int] = None
    scheduled_start: Optional[str] = Field(
        None,
        description=(
            "稼働開始日時。ISO8601形式(例: 2026-08-19T14:00:00+09:00)。"
            "ユーザーの投稿から一意に導出できる場合のみ設定し、できない場合はnullのままにすること"
        ),
    )
    missing_or_vague_fields: List[str] = Field(default_factory=list)
    inferred_fields: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "ユーザーが明示していないが投稿内容から推定して補った項目について、"
            "{項目名: 推定根拠} を設定する。項目名は task_name/due_date/priority/"
            "estimated_mins/micro_action/scheduled_start のいずれか。"
            "根拠は「14:30開始+30分から算出」のように簡潔に書くこと。"
            "ユーザーが明示した項目は含めないこと"
        ),
    )
    pm_response: str = Field(description="ユーザーへ返信するメッセージ(厳格なPMのトーン)")
    # 重複プロンプト対策はここ(フィールド説明)では行わない: LLMは固定文の内容を
    # 知らないため、プロンプト側の指示だけでは重複を防ぎようがない(コードレビュー
    # 指摘)。is_ready=Trueの場合、pm_responseはagent.handle_task_collectionが
    # 意図的にSlackへ表示しない(5項目確定→開始時刻確認は定型フェーズのため、
    # 固定文のみを表示する)。実際の重複防止はそのコード側の分岐で行っている。

    @model_validator(mode="after")
    def _validate_ready_fields(self) -> "TaskExtraction":
        """is_ready=Trueなのに必須項目のいずれかがNoneのまま、というLLMの出力揺れを防ぐ。
        ここでValueErrorを投げると_invoke_structured()のフォールバック(生テキスト+JSON抽出+
        再試行)が拾う既存の仕組みに乗る。

        Phase 3項目3: 必須項目は優先度によって変わる(見積もりは優先度によらず常に
        必須。5分着手アクションはP0のみ必須)。`required_extraction_fields_for_priority`
        で判定する(稼働開始は別フェーズで扱うためここでは検証しない)。"""
        if self.is_ready:
            values = {
                "task_name": self.task_name,
                "due_date": self.due_date,
                "priority": self.priority,
                "micro_action": self.micro_action,
                "estimated_mins": self.estimated_mins,
            }
            required_names = required_extraction_fields_for_priority(self.priority)
            missing = [name for name in sorted(required_names) if values.get(name) is None]
            if missing:
                raise ValueError(
                    f"is_ready=Trueですが必須フィールドが欠落しています: {missing}"
                )
        return self


class PostponeJudgement(BaseModel):
    is_legitimate: bool = Field(
        description="外部要因によるブロッカーなど正当な延期理由ならtrue。怠惰や自己都合ならfalse"
    )
    new_due_date: Optional[str] = Field(None, description="YYYY-MM-DD形式")
    pm_response: str = Field(description="ユーザーへ返信するメッセージ(厳格なPMのトーン)")


class TaskDecomposition(BaseModel):
    is_too_large: bool = Field(description="タスクの粒度が大きすぎて分解が必要ならtrue")
    subtasks: List[str] = Field(default_factory=list, description="今日中に終わる単位に分解した候補(2〜5件)")
    pm_response: str = Field(description="ユーザーへ返信するメッセージ(厳格なPMのトーン)")


class StartTimeExtraction(BaseModel):
    is_confirmed: bool = Field(description="一意な開始日時が確定できればtrue")
    start_datetime: Optional[str] = Field(None, description="ISO8601形式 (例: 2026-08-19T14:00:00+09:00)")
    pm_response: str = Field(description="ユーザーへ返信するメッセージ(厳格なPMのトーン)")


# extractor/postpone_judge/decomposer/start_time_extractor は configure() で
# llm.with_structured_output(...) により構築される(llmがNoneのままだと構築できないため)。

_START_TIME_INSTRUCTIONS = (
    "# 稼働開始時刻の確認\n"
    "タスクの5項目(タスク名/締切/優先度/5分着手アクション/見積もり)は既に確定済みです。"
    "今回は「いつから着手するか」を厳格に確認してください。\n"
    "- 「14時から」「30分後」「明日の朝イチ」等の相対表現は、必ず現在日時を基準に絶対日時"
    "(ISO8601、タイムゾーン付き。例: 2026-08-19T14:00:00+09:00)に解決し、"
    "is_confirmed=true, start_datetimeに設定すること。\n"
    "- 「あとで」「気が向いたら」「そのうち」等の曖昧な表現は、一意な日時が確定できないため"
    "is_confirmed=falseとし、具体的な時刻を厳しく聞き返すこと。妥協や優しい言い換えは禁止。"
)


# extract_json_from_text は pure.py からimport済み(R-1)。


def _invoke_structured(model_cls: type, structured_llm, messages: List) -> Any:
    """structured_output呼び出しを試み、失敗した場合はrawテキスト+JSON抽出にフォールバックする。"""
    try:
        return structured_llm.invoke(messages)
    except anthropic.APIError:
        # API自体の障害(レート制限・認証エラー等)はフォールバックしても解決しないため
        # そのまま呼び出し元(on_message)に伝搬させて詳細エラーを返させる。
        raise
    except (OutputParserException, ValidationError, ValueError, KeyError, TypeError) as e:
        logger.warning(
            "structured output の解析に失敗したため、rawレスポンス+JSON抽出にフォールバックします: %s",
            e,
        )

    fallback_messages = list(messages) + [
        HumanMessage(
            content=(
                "直前の指示内容を、単一のJSONオブジェクトとしてのみ出力してください。"
                "説明文やマークダウンのコードブロック(```)、前後の付随テキストは一切不要です。"
                f"JSONスキーマ: {json.dumps(model_cls.model_json_schema(), ensure_ascii=False)}"
            )
        )
    ]
    raw = llm.invoke(fallback_messages)
    raw_text = raw.content if isinstance(raw.content, str) else str(raw.content)
    data = extract_json_from_text(raw_text)
    return model_cls(**data)


# ---------------------------------------------------------------------------
# Local state (per Slack thread) — survives restarts via a flat JSON file.
# 並行するBoltリスナー間の競合を防ぐため、読み書きは必ず state_lock() 配下で行うこと。
# ---------------------------------------------------------------------------

_state_lock = threading.RLock()


@contextmanager
def state_lock():
    with _state_lock:
        yield


def _load_state() -> Dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        # utf-8-sig: 一部のエディタ/ツールがBOM付きUTF-8で保存しても誤って「破損」扱いしないため。
        return json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        corrupt_path = STATE_FILE.with_name(
            f"state.json.corrupt.{datetime.now(ZoneInfo(TIMEZONE)).strftime('%Y%m%d%H%M%S')}"
        )
        STATE_FILE.rename(corrupt_path)
        logger.error(
            "state.jsonが破損していたため %s に退避し、状態を空で再構築します。", corrupt_path
        )
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    """同一ディレクトリに一時ファイルを書き、os.replace()でアトミックに置き換える。
    書き込み中のプロセスクラッシュでstate.jsonが破損することを防ぐ。

    G-12:
      - tmp_path の代入が with の内側(json.dump の後)にあったため、json.dump が
        例外を投げると delete=False の一時ファイルが孤児として残っていた
        (実データで10日に2件漏れていた)。名前を先に確保し、失敗時は必ず削除する。
      - flush() + os.fsync() を追加。これが無いとOSのページキャッシュに残ったままで、
        docstringが主張する「クラッシュしてもstate.jsonが壊れない」が成立しない。
    """
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(STATE_FILE.parent), delete=False, suffix=".tmp"
        ) as tmp:
            tmp_path = tmp.name
            json.dump(state, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, STATE_FILE)
        tmp_path = None  # 置き換え成功。削除対象ではない
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                logger.exception("state.json一時ファイルの削除に失敗しました: %s", tmp_path)


def _cleanup_orphan_state_tmp_files() -> None:
    """G-12: 過去のクラッシュ/強制終了で残った `*.tmp` を起動時に掃除する。
    `_save_state` 側は修正済みだが、既に残っているものは自然には消えない。"""
    if STATE_FILE is None:
        return
    try:
        orphans = list(STATE_FILE.parent.glob("*.tmp"))
    except OSError:
        logger.exception("state.json一時ファイルの走査に失敗しました")
        return
    removed = 0
    for path in orphans:
        try:
            path.unlink()
            removed += 1
        except OSError:
            logger.exception("孤児の一時ファイルを削除できませんでした: %s", path)
    if removed:
        logger.info("起動時に孤児のstate.json一時ファイルを %d 件削除しました", removed)


# R-1: import agent 単体では state.json を読みに行かない(STATE_FILEはconfigure()が設定する)。
# configure()がSTATE.clear(); STATE.update(_load_state())で中身を差し替える。
STATE: Dict[str, Any] = {}


def _key(channel: str, thread_ts: str) -> str:
    return f"{channel}:{thread_ts}"


def _iso_now() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).isoformat()


def _awaiting_expires_at() -> str:
    """1-A: awaiting_*状態に入る際のタイムアウト期限(既定30分)を返す。"""
    return (datetime.now(ZoneInfo(TIMEZONE)) + timedelta(minutes=AWAITING_INPUT_TIMEOUT_MINUTES)).isoformat()


# R-3: stage=="completed"のtombstoneも「active」と同じ寿命で削除対象に含める。
_GC_TARGET_THREAD_STAGES = {"active", "completed"}


def _gc_stale_active_entries(max_age_days: int = _ACTIVE_ENTRY_MAX_AGE_DAYS) -> None:
    """長期間更新されていないスレッド状態エントリを削除する。
    state.jsonの単調増加を防ぐ(起動時および日次ジョブから呼び出す)。

    G-9: 従来は stage in (active, completed) だけを対象にしていたため、awaiting_* /
    collecting / pending_write が永久に残っていた(実データでも8件中5件がGC不能)。
    特に pending_write は `_register_new_task` が pending_task を捨てて置き換えるため、
    その書き込みが failed_writes に落ちるとスレッドが永久に無反応になる
    (on_messageが👀を付けるだけで何も返さず、ユーザーは登録も脱出もできない)。
    ステージを問わず期限付きで回収する。"""
    cutoff = datetime.now(ZoneInfo(TIMEZONE)) - timedelta(days=max_age_days)
    with state_lock():
        stale_keys = []
        for k, v in STATE.items():
            if k in _RESERVED_STATE_KEYS or not isinstance(v, dict):
                continue
            if "stage" not in v:
                continue  # スレッド状態エントリではない
            updated_at = v.get("updated_at")
            if not updated_at:
                # G-9: on_consult/on_postponeが書くawaiting_*にはupdated_atが無かった。
                # 書き込み側は修正済みだが、既存のstate.jsonに残っている分を回収できる
                # よう、updated_atが無いエントリは「基準時刻不明=回収対象」として扱う。
                stale_keys.append(k)
                continue
            try:
                updated_dt = datetime.fromisoformat(updated_at)
            except ValueError:
                stale_keys.append(k)
                continue
            if updated_dt < cutoff:
                stale_keys.append(k)
        for k in stale_keys:
            del STATE[k]
        if stale_keys:
            _save_state(STATE)
            logger.info(
                "%d日以上更新のない(またはupdated_atを持たない)スレッド状態を %d 件削除しました",
                max_age_days,
                len(stale_keys),
            )
    # R-4: done/abandonedのタイマーが永久に残らないよう、7日以上更新のないものを削除する。
    _gc_stale_timers()
    # G-9: failed_writesにも保持期間を設ける(手動対応の猶予を置いたうえで回収する)。
    _gc_failed_writes()


def _gc_failed_writes(max_age_days: int = _FAILED_WRITE_MAX_AGE_DAYS) -> None:
    """G-9: failed_writes は退避専用で削除処理が無く、無制限に貯まっていた。
    #alertsで通知済みなので、一定期間を過ぎたものは回収する。"""
    cutoff = datetime.now(ZoneInfo(TIMEZONE)) - timedelta(days=max_age_days)
    with state_lock():
        failed = STATE.get("failed_writes", {})
        stale = []
        for write_id, entry in failed.items():
            created = _parse_iso_safe(entry.get("created_at")) if isinstance(entry, dict) else None
            if created is None or created < cutoff:
                stale.append(write_id)
        for write_id in stale:
            del failed[write_id]
        if stale:
            _save_state(STATE)
            logger.info("%d日以上前のfailed_writesを %d 件削除しました", max_age_days, len(stale))
    # R-4: 発火済みで消し漏れたreminders(run_atが30日以上前)を削除する。
    _gc_stale_reminders()
    # C-6: processed_events(冪等性キャッシュ)のTTL切れも同じ日次GCで削除する。
    _gc_processed_events()


def _gc_stale_timers(max_age_days: int = _DONE_TIMER_MAX_AGE_DAYS) -> None:
    """R-4: state が done/abandoned のまま最終更新から7日以上経過したタイマーエントリを削除する。
    running/pausedは対象外(進行中のタスクを誤って消さないため)。"""
    cutoff = datetime.now(ZoneInfo(TIMEZONE)) - timedelta(days=max_age_days)
    with state_lock():
        timers = STATE.get("timers", {})
        stale_ids = []
        for page_id, entry in timers.items():
            # G-9: state=None(着手前)のタイマーは done/abandoned ではないため対象外
            # だったが、実データに `state: None` かつ updated_at 無しの孤児が残っていた。
            # 進行中(running/paused)でないものは回収対象に含める。
            if entry.get("state") in ("running", "paused"):
                continue
            updated_dt = _parse_iso_safe(entry.get("updated_at"))
            if updated_dt is None:
                # G-9: updated_atが無いエントリは基準時刻が無く永久に残っていた。
                stale_ids.append(page_id)
            elif updated_dt < cutoff:
                stale_ids.append(page_id)
        for page_id in stale_ids:
            del timers[page_id]
        if stale_ids:
            _save_state(STATE)
            logger.info(
                "%d日以上更新のない(または進行中でない)タイマーを %d 件削除しました",
                max_age_days,
                len(stale_ids),
            )


def _gc_stale_reminders(max_age_days: int = _REMINDER_MAX_AGE_DAYS) -> None:
    """R-4: run_atが30日以上前のまま残っているremindersエントリ(発火済みで消し漏れたもの等)
    を削除する。"""
    cutoff = datetime.now(ZoneInfo(TIMEZONE)) - timedelta(days=max_age_days)
    with state_lock():
        reminders = STATE.get("reminders", {})
        stale_ids = []
        for job_id, entry in reminders.items():
            run_at = _parse_iso_safe(entry.get("run_at"))
            if run_at is not None and run_at < cutoff:
                stale_ids.append(job_id)
        for job_id in stale_ids:
            del reminders[job_id]
        if stale_ids:
            _save_state(STATE)
            logger.info(
                "%d日以上前のrun_atを持つ reminders を %d 件削除しました",
                max_age_days,
                len(stale_ids),
            )


# ---------------------------------------------------------------------------
# Duplicate Slack event suppression (Socket Modeの再送に対する冪等性)
# C-6: インメモリLRUを高速パスの正として使いつつ、state.json の processed_events に
# 永続化する。プロセス再起動をまたいだSlackの再送でも二重登録を防ぐ。
# ---------------------------------------------------------------------------

_SEEN_EVENT_IDS: "OrderedDict[str, float]" = OrderedDict()
_seen_event_lock = threading.Lock()
_SEEN_EVENT_TTL_SECONDS = 3600
_SEEN_EVENT_MAX_SIZE = 5000

_PROCESSED_EVENTS_TTL_SECONDS = 3600
_PROCESSED_EVENTS_MAX_SIZE = 5000
_PROCESSED_EVENTS_FLUSH_INTERVAL_SECONDS = 5.0
_last_processed_events_flush = 0.0
_processed_events_flush_lock = threading.Lock()


def _is_event_processed_persisted(event_id: str) -> bool:
    with state_lock():
        return event_id in STATE.get("processed_events", {})


def _mark_event_processed(event_id: str) -> None:
    """毎イベントでディスクに書かないよう、5秒間隔でデバウンスして書き出す。"""
    global _last_processed_events_flush
    now_iso = datetime.now(ZoneInfo(TIMEZONE)).isoformat()
    with state_lock():
        processed = STATE.setdefault("processed_events", {})
        processed[event_id] = now_iso
        if len(processed) > _PROCESSED_EVENTS_MAX_SIZE:
            oldest_ids = sorted(processed, key=lambda k: processed[k])[: len(processed) - _PROCESSED_EVENTS_MAX_SIZE]
            for old_id in oldest_ids:
                del processed[old_id]
        with _processed_events_flush_lock:
            now_mono = time.monotonic()
            should_flush = now_mono - _last_processed_events_flush >= _PROCESSED_EVENTS_FLUSH_INTERVAL_SECONDS
            if should_flush:
                _last_processed_events_flush = now_mono
        if should_flush:
            _save_state(STATE)


def _gc_processed_events(max_age_seconds: int = _PROCESSED_EVENTS_TTL_SECONDS) -> None:
    """TTL切れのprocessed_eventsを削除する(Phase1-3の日次GCジョブと同じタイミングで呼ぶ)。
    _parse_iso_safe はこのモジュール後方(リマインド節)で定義されているが、Pythonの関数解決は
    呼び出し時に行われるため、モジュール全体の読み込みが完了していれば問題なく呼び出せる。"""
    cutoff = datetime.now(ZoneInfo(TIMEZONE)) - timedelta(seconds=max_age_seconds)
    with state_lock():
        processed = STATE.get("processed_events", {})
        stale_ids = []
        for eid, ts in processed.items():
            parsed = _parse_iso_safe(ts)
            if parsed is not None and parsed < cutoff:
                stale_ids.append(eid)
        for eid in stale_ids:
            del processed[eid]
        if stale_ids:
            _save_state(STATE)
            logger.info("期限切れのprocessed_eventsを%d件削除しました", len(stale_ids))


def _is_duplicate_event(event_id: str) -> bool:
    now = time.monotonic()
    with _seen_event_lock:
        while _SEEN_EVENT_IDS:
            oldest_id, oldest_ts = next(iter(_SEEN_EVENT_IDS.items()))
            if now - oldest_ts > _SEEN_EVENT_TTL_SECONDS:
                _SEEN_EVENT_IDS.popitem(last=False)
            else:
                break
        if event_id in _SEEN_EVENT_IDS:
            _SEEN_EVENT_IDS.move_to_end(event_id)
            return True

    # インメモリキャッシュに無くても、永続化されたprocessed_eventsを確認する
    # (プロセス再起動をまたいだSlackの再送に対応するため)。
    if _is_event_processed_persisted(event_id):
        with _seen_event_lock:
            _SEEN_EVENT_IDS[event_id] = now
        return True

    with _seen_event_lock:
        _SEEN_EVENT_IDS[event_id] = now
        while len(_SEEN_EVENT_IDS) > _SEEN_EVENT_MAX_SIZE:
            _SEEN_EVENT_IDS.popitem(last=False)
    _mark_event_processed(event_id)
    return False


# ---------------------------------------------------------------------------
# Notion write queue — Notion側の一時障害からユーザー入力を保全する(2-9)。
# 新しい永続化機構は作らず、Phase 1の state_lock()/アトミック書き込みをそのまま使う。
# ---------------------------------------------------------------------------

# エラー分類・重複排除キー・バックオフ計算は pure.py からimport済み(R-1)。
# ここではメッセージ文言と番兵値のみ定義する。

_PENDING_WRITE_MESSAGE = (
    "⚠️ Notionへの登録が一時的に失敗しました。内容は保持しており、自動で再試行します。"
    "再投稿は不要です。復旧次第このスレッドに通知します。"
)

_QUEUED = object()  # _write_or_queue()がキュー投入したことを呼び出し元に伝える番兵値


def _enqueue_pending_write(
    op: str,
    payload: Dict[str, Any],
    channel: str,
    thread_ts: str,
    error: Exception,
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """pending_writesに積む。同一の重複排除キー(_pending_write_key)の既存エントリがあれば
    上書きする(例: ステータス更新が2回失敗したら最後の値だけ残す)。

    G-7: 上書き時に世代(generation)を進める。フラッシュはロック外でNotion I/Oを行うため、
    その最中に同じキーへ新しい内容が積まれることがある。世代を照合せずにpopすると、
    in-flightだった古い内容の成功をもって新しい内容を消してしまい、ユーザーには
    「保持して再試行します」と伝えたまま永久に実行されない。
    あわせて attempts と created_page_id(二段階コミットのチェックポイント)を引き継ぐ。
    attemptsをリセットするとリトライ上限に永久に到達せず、created_page_idを失うと
    同じタスクが二重登録される。"""
    write_id = _pending_write_key(op, payload, channel, thread_ts)
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        pending = STATE.setdefault("pending_writes", {})
        previous = pending.get(write_id) or {}
        entry = {
            "op": op,
            "payload": payload,
            "channel": channel,
            "thread_ts": thread_ts,
            "attempts": previous.get("attempts", 0) + 1,
            "generation": previous.get("generation", 0) + 1,
            "last_error": str(error),
            "created_at": previous.get("created_at", now.isoformat()),
            "next_retry_at": (now + timedelta(minutes=PENDING_WRITE_BACKOFF_MINUTES[0])).isoformat(),
        }
        if previous.get("created_page_id"):
            entry["created_page_id"] = previous["created_page_id"]
        if previous.get("reminder_job_id"):
            entry["reminder_job_id"] = previous["reminder_job_id"]
        if extra:
            entry.update(extra)
        pending[write_id] = entry
        _save_state(STATE)
    logger.warning("Notion書き込みをpending_writesに積みました (op=%s, write_id=%s): %s", op, write_id, error)
    return write_id


def _write_or_queue(
    op: str, payload: Dict[str, Any], channel: str, thread_ts: str, execute, extra: Optional[Dict[str, Any]] = None
):
    """Notion書き込みを実行する。リトライ尽きた一時エラーのみpending_writesに積み_QUEUEDを返す。
    それ以外の失敗(validation_error/権限エラー/object_not_found等)はNotionTaskErrorをそのまま
    送出する(呼び出し元、または on_message の共通ハンドラ _report_notion_error に処理させる)。
    extraはpending_writesエントリに追加で持たせたいフィールド(例: reminder_job_id)。"""
    try:
        return execute()
    except NotionTaskError as e:
        if _classify_notion_error(e) == "queue":
            _enqueue_pending_write(op, payload, channel, thread_ts, e, extra=extra)
            return _QUEUED
        raise


def _notification_policy() -> NotificationPolicy:
    if SETTINGS is None:
        return NotificationPolicy()
    return NotificationPolicy(SETTINGS.work_start, SETTINGS.work_end,
                              SETTINGS.work_days, SETTINGS.notification_level)


_operation_lock = threading.RLock()


def _serialized_operation(func):
    """Keep the journal, remote write and finalization in a single execution lane.
    This lock is distinct from state_lock: Slack I/O never holds state_lock.
    """
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        with _operation_lock:
            return func(*args, **kwargs)
    return wrapped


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


def _task_write_pending(page_id):
    with state_lock():
        for entry in STATE.get("pending_writes", {}).values():
            payload = entry.get("payload", {})
            if entry.get("created_page_id") == page_id:
                return True
            if payload.get("page_id") == page_id and (
                entry.get("op") in {"complete_task", "defer_task"} or
                payload.get("status") == STATUS_DONE
            ):
                return True
    return False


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


def _report_notion_error(client, channel: str, thread_ts: str, key: Optional[str], error: NotionTaskError) -> None:
    """queue以外に分類されたNotionTaskErrorをユーザー/#alertsに報告する共通処理。"""
    outcome = _classify_notion_error(error)
    if outcome == "auth":
        client.chat_postMessage(
            channel=CHANNEL_ALERTS_ID,
            text=(
                f"🚨 Notion連携の権限/設定エラーです。詳細: {error}\n"
                "管理者は至急、インテグレーションの権限設定を確認してください。"
            ),
        )
    if outcome == "not_found" and key:
        with state_lock():
            STATE.pop(key, None)
            _save_state(STATE)
    logger.exception("Notion連携エラー: %s", error)
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=(
            "⚠️ Notion連携エラーが発生しました。\n"
            f"詳細: {error}\n"
            "Notion側のデータベース設定(プロパティ名・Statusの選択肢等)をご確認のうえ、"
            "もう一度お試しください。"
        ),
    )


def _execute_notion_op(op: str, payload: Dict[str, Any]) -> Any:
    if op == "create_task":
        # G-1: statusを渡していなかったため、過去開始時刻で積まれたタスク
        # (_register_new_taskがpayload["status"]=In Progressを入れる)がリプレイ時だけ
        # Readyに戻っていた。payloadに無い場合のみcreate_task側の既定に委ねる。
        extra = {"status": payload["status"]} if payload.get("status") else {}
        if payload.get("request_id"):
            extra["request_id"] = payload["request_id"]
        return notion.create_task(
            task_name=payload["task_name"],
            due_date=payload["due_date"],
            priority=payload["priority"],
            estimated_mins=payload["estimated_mins"],
            micro_action=payload["micro_action"],
            pm_feedback=payload.get("pm_feedback", ""),
            slack_user_id=payload.get("slack_user_id"),
            scheduled_start=payload.get("scheduled_start"),
            time_block=payload.get("time_block"),
            **extra,
        )
    if op == "defer_task":
        notion.defer_task(payload["page_id"])
        return None
    if op == "update_status":
        notion.update_status(payload["page_id"], payload["status"])
        return None
    if op == "update_due_date":
        notion.update_due_date(payload["page_id"], payload["due_date"])
        return None
    if op == "append_pm_feedback":
        notion.append_pm_feedback(payload["page_id"], payload["text"])
        return None
    if op == "update_scheduled_start":
        notion.update_scheduled_start(payload["page_id"], payload["scheduled_start"], payload["time_block"])
        return None
    if op == "clear_schedule":
        notion.clear_schedule(payload["page_id"])
        return None
    if op == "record_completion":
        notion.record_completion(
            payload["page_id"],
            start_time=payload["start_time"],
            end_time=payload["end_time"],
            actual_mins=payload["actual_mins"],
            break_mins=payload["break_mins"],
            # G-1: actual_sourceを渡していなかったため、リプレイ時だけ
            # Actual Sourceが空欄になり、実測/自己申告の区別が失われていた。
            actual_source=payload.get("actual_source"),
        )
        return None
    if op == "complete_task":
        # G-1本体: この分岐が無かったため、計測データのある完了がキューに積まれると
        # フラッシュのたびにValueErrorで落ち、キュー全体が永久に停止していた。
        notion.complete_task(
            payload["page_id"],
            start_time=payload.get("start_time"),
            end_time=payload.get("end_time"),
            actual_mins=payload.get("actual_mins"),
            break_mins=payload.get("break_mins"),
            actual_source=payload.get("actual_source"),
        )
        return None
    raise ValueError(f"未知のpending_write op: {op!r}")


def _format_delay_minutes(created_at_iso: Optional[str]) -> str:
    if not created_at_iso:
        return "不明"
    try:
        created = datetime.fromisoformat(created_at_iso)
    except ValueError:
        return "不明"
    minutes = max(0, round((datetime.now(ZoneInfo(TIMEZONE)) - created).total_seconds() / 60))
    return f"{minutes}分"


def _backfill_reminder_page_id(reminder_job_id: str, page_id: str) -> None:
    """C-4-a: pending_writesがcreate_task成功時に、page_id=Noneで登録済みのreminders
    エントリ(本体+chase15/chase30派生分すべて)へpage_idを埋める。"""
    with state_lock():
        reminders = STATE.get("reminders", {})
        touched = False
        for jid, r in reminders.items():
            if jid == reminder_job_id or jid.startswith(reminder_job_id + "_"):
                r["page_id"] = page_id
                touched = True
        if touched:
            _save_state(STATE)


def _handle_pending_write_success(
    client,
    op: str,
    payload: Dict[str, Any],
    channel: str,
    thread_ts: str,
    result: Any,
    delay_text: str,
    reminder_job_id: Optional[str] = None,
) -> None:
    if op == "create_task":
        page_id = result
        task = TaskExtraction(
            is_ready=True,
            task_name=payload["task_name"],
            due_date=payload["due_date"],
            priority=payload["priority"],
            estimated_mins=payload["estimated_mins"],
            micro_action=payload["micro_action"],
            pm_response="",
        )
        with state_lock():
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
                text=f"✅ 復旧しました。「{payload['task_name']}」をNotionに登録済みです。(遅延: {delay_text})",
                blocks=build_task_card(page_id, task, timer_state=timer.get("state"), timer_entry=timer),
            )
        key = _key(channel, thread_ts)
        with state_lock():
            STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
            STATE.setdefault("timers", {}).setdefault(page_id, {}).update({
                "owner_user_id": payload.get("slack_user_id"),
                "channel": channel,
                "thread_ts": thread_ts,
                "message_ts": posted["ts"],
                "task_name": payload["task_name"],
            })
            _save_state(STATE)
        with state_lock():
            has_reminder = bool(reminder_job_id) and any(
                jid == reminder_job_id or jid.startswith(reminder_job_id + "_")
                for jid in STATE.get("reminders", {})
            )
        if has_reminder:
            _backfill_reminder_page_id(reminder_job_id, page_id)
        elif payload.get("scheduled_start") and payload.get("status") != STATUS_IN_PROGRESS:
            # reminder_job_idが無い(古いエントリ等)場合のフォールバック: 新規に登録する。
            run_at = _parse_iso_safe(payload["scheduled_start"])
            if run_at:
                _schedule_start_reminder(
                    page_id=page_id,
                    channel=channel,
                    thread_ts=thread_ts,
                    task_name=payload["task_name"],
                    micro_action=payload["micro_action"],
                    run_at=run_at,
                )
    else:
        _finalize_local_write(op, payload, channel, thread_ts)
        if payload.get("page_id"):
            _rerender_card(client, payload["page_id"])
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"✅ 復旧しました。Notionへの反映が完了しました。(遅延: {delay_text})",
        )


def _release_thread_after_failed_write(client, op: str, channel: str, thread_ts: str, reason: str) -> None:
    """G-9(d): create_taskが最終的に失敗したとき、`pending_write`ステージのスレッドキーを
    解放してユーザーに通知する。

    `_register_new_task` は `STATE[key] = {"stage": "pending_write", ...}` に置き換えて
    pending_task を捨てるため、解放しないと `on_message` はそのスレッドの全発言に
    👀 を付けるだけで何も返さなくなる(ユーザーは登録も脱出もできず、説明も受けられない)。"""
    if op != "create_task":
        return
    key = _key(channel, thread_ts)
    with state_lock():
        state = STATE.get(key)
        if not isinstance(state, dict) or state.get("stage") != "pending_write":
            return
        STATE.pop(key, None)
        _save_state(STATE)
    try:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ Notionへの登録が最終的に失敗しました。\n"
                f"理由: {reason}\n"
                "この登録は取り消されました。お手数ですが、もう一度投稿し直してください。"
            ),
        )
    except Exception:
        logger.exception("登録失敗の通知送信に失敗しました (channel=%s, thread_ts=%s)", channel, thread_ts)


def _quarantine_pending_write(client, write_id: str, op: str, *, reason: str) -> None:
    """G-1: 復旧の見込みが無いキューエントリをfailed_writesへ退避し、#alertsへ通知する。
    キューに残したままだと同じ場所で失敗し続け、後続の全書き込みを巻き添えにするため、
    必ずpending_writesから取り除くこと。"""
    with state_lock():
        current = STATE.get("pending_writes", {}).pop(write_id, None)
        if current is not None:
            STATE.setdefault("failed_writes", {})[write_id] = {**current, "last_error": reason}
            _save_state(STATE)
    if current is None:
        return
    try:
        client.chat_postMessage(
            channel=CHANNEL_ALERTS_ID,
            text=(
                f"🚨 保留中のNotion書き込みを退避しました(op={op})。\n理由: {reason}\n"
                "failed_writesに退避済みです。手動対応が必要です。"
            ),
        )
    except Exception:
        logger.exception("退避通知の送信に失敗しました (write_id=%s)", write_id)


@_serialized_operation
def _flush_pending_writes(client) -> None:
    """2分間隔のスケジュールジョブから呼び出す。next_retry_atを過ぎたエントリのみ処理する。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        pending_snapshot = copy.deepcopy(list(STATE.get("pending_writes", {}).items()))

    for write_id, entry in pending_snapshot:
        try:
            next_retry_at = datetime.fromisoformat(entry["next_retry_at"])
        except (KeyError, ValueError):
            next_retry_at = now
        if next_retry_at > now:
            continue

        op = entry["op"]
        payload = entry["payload"]
        channel = entry["channel"]
        thread_ts = entry["thread_ts"]

        # N-5: 二段階コミット。create_taskがNotion側では実際に成功したのに、
        # pending_writesから削除する前にプロセスが落ちると、次回フラッシュで同じ
        # create_taskが再実行され二重登録される。成功直後にcreated_page_idを書き込んで
        # から削除することで、再実行時は「既に作成済み」を検知して再作成をスキップする。
        checkpointed_page_id = entry.get("created_page_id") if op == "create_task" else None

        try:
            if checkpointed_page_id or entry.get("notion_done"):
                result = checkpointed_page_id
            else:
                result = _execute_notion_op(op, payload)
                with state_lock():
                    current = STATE.get("pending_writes", {}).get(write_id)
                    if current is not None and current.get("generation", 0) == entry.get("generation", 0):
                        current["notion_done"] = True
                        if op == "create_task":
                            current["created_page_id"] = result
                        _save_state(STATE)
        except NotionTaskError as e:
            outcome = _classify_notion_error(e)
            # G-10: Slack投稿をstate_lock内で行うと、429やハングで最大30秒(SDK既定
            # タイムアウト)ロックを保持し、その間ボタン操作(_guard_button/on_start)が
            # ロック待ちで停止してBoltの3秒ackを落とす(Slackが再送し二重着手になる)。
            # 投稿内容はロック内で組み立て、投稿自体はロック解放後に行う。
            alert_text: Optional[str] = None
            gave_up = False
            with state_lock():
                current = STATE.get("pending_writes", {}).get(write_id)
                if current is None:
                    continue
                if outcome != "queue":
                    STATE["pending_writes"].pop(write_id, None)
                    STATE.setdefault("failed_writes", {})[write_id] = {**current, "last_error": str(e)}
                    _save_state(STATE)
                    alert_text = (
                        f"🚨 保留中のNotion書き込みが致命的エラーで失敗しました(op={op})。"
                        f"詳細: {e}\nfailed_writesに退避しました。手動対応が必要です。"
                    )
                    gave_up = True
                else:
                    attempts = current.get("attempts", 0) + 1
                    current["attempts"] = attempts
                    current["last_error"] = str(e)
                    if attempts > PENDING_WRITE_MAX_ATTEMPTS:
                        STATE["pending_writes"].pop(write_id, None)
                        STATE.setdefault("failed_writes", {})[write_id] = current
                        _save_state(STATE)
                        alert_text = (
                            f"🚨 保留中のNotion書き込みが{PENDING_WRITE_MAX_ATTEMPTS}回のリトライ上限に"
                            f"達しました(op={op})。failed_writesに退避しました。手動対応が必要です。"
                        )
                        gave_up = True
                    else:
                        delay = _next_pending_write_delay_minutes(attempts)
                        current["next_retry_at"] = (now + timedelta(minutes=delay)).isoformat()
                        _save_state(STATE)

            if alert_text:
                try:
                    client.chat_postMessage(channel=CHANNEL_ALERTS_ID, text=alert_text)
                except Exception:
                    logger.exception("pending_write退避の#alerts通知に失敗しました (write_id=%s)", write_id)
            if gave_up:
                # G-9(d): 登録が最終的に失敗したスレッドを解放し、ユーザーに通知する。
                _release_thread_after_failed_write(client, op, channel, thread_ts, str(e))
            continue
        except Exception as e:
            # G-1: NotionTaskError以外の想定外例外(未知opのValueError等)がここを
            # 素通りすると、forループごと抜けて後続エントリが永久にフラッシュされなく
            # なる(そのエントリもpopされないため2分ごとに同じ場所で死に続ける)。
            # 1エントリの失敗でキュー全体を止めないよう、退避して次へ進む。
            logger.exception("保留中のNotion書き込みで想定外の例外が発生しました (op=%s, write_id=%s)", op, write_id)
            _quarantine_pending_write(
                client, write_id, op,
                reason=f"想定外の例外: {type(e).__name__}: {e}",
            )
            continue

        try:
            with state_lock():
                # G-7: ロック外のNotion I/O中に同じキーへ新しい内容が再キューされて
                # いる場合がある。世代が進んでいたら、それは「自分が実行したエントリ」
                # ではないのでpopしてはいけない(新しい内容を消してしまう)。
                current = STATE.get("pending_writes", {}).get(write_id)
                if current is not None and current.get("generation", 0) != entry.get("generation", 0):
                    logger.info(
                        "フラッシュ中に新しい内容が再キューされたため、このエントリはpopしません "
                        "(op=%s, write_id=%s)", op, write_id,
                    )
                    entry_snapshot = None
                else:
                    entry_snapshot = copy.deepcopy(STATE.get("pending_writes", {}).get(write_id))
                    _save_state(STATE)
            if entry_snapshot is None:
                continue
            delay_text = _format_delay_minutes(entry_snapshot.get("created_at"))
            _handle_pending_write_success(
                client,
                op,
                payload,
                channel,
                thread_ts,
                result,
                delay_text,
                reminder_job_id=entry_snapshot.get("reminder_job_id"),
            )
            with state_lock():
                current = STATE.get("pending_writes", {}).get(write_id)
                if current is not None and current.get("generation", 0) == entry.get("generation", 0):
                    STATE["pending_writes"].pop(write_id, None)
                    _save_state(STATE)
        except Exception:
            # Keep the successful Notion checkpoint until Slack/local recovery succeeds.
            # The next sweep retries finalization without repeating the remote write.
            logger.exception("保留中のNotion書き込みの成功後処理に失敗しました (op=%s, write_id=%s)", op, write_id)


# タイマー純関数群(_timer_start/_pause/_resume/_complete/_abandon/_actual_mins/...)、
# _format_accuracy_report、_truncate は pure.py からimport済み(R-1)。
# _format_accuracy_report呼び出し時はACCURACY_TOLERANCEを明示的に渡すこと(pure.py側は
# グローバルを読まない設計のため)。

# ---------------------------------------------------------------------------
# Block Kit
# ---------------------------------------------------------------------------

_HEADER_TASK_NAME_MAX_CHARS = 140
_SECTION_FIELD_MAX_CHARS = 2000


def _timer_status_line(
    timer_state: Optional[str], timer_entry: Optional[Dict[str, Any]], now: datetime
) -> Optional[str]:
    if timer_state is None or timer_entry is None:
        return None
    if timer_state == "running":
        elapsed = round(_timer_elapsed_seconds(timer_entry, now) / 60)
        return f"*状態:* ⏱️ 作業中 (経過 {_format_elapsed_minutes(elapsed)})"
    if timer_state == "paused":
        break_mins = round(_timer_current_break_seconds(timer_entry, now) / 60)
        return f"*状態:* ☕ 休憩中 (休憩 {break_mins}分)"
    if timer_state == "done":
        actual = _timer_actual_mins(timer_entry)
        brk = _timer_break_mins(timer_entry)
        return f"*状態:* ✅ 完了 (実績 {actual}分 / 休憩 {brk}分)"
    if timer_state == "abandoned":
        return "*状態:* ⚠️ 放置により中断（要再着手）"
    return None


def _card_button(text: str, action_id: str, page_id: str, style: Optional[str] = None) -> Dict[str, Any]:
    element: Dict[str, Any] = {
        "type": "button",
        "text": {"type": "plain_text", "text": text, "emoji": True},
        "action_id": action_id,
        "value": page_id,
    }
    if style:
        element["style"] = style
    return element


def _card_action_elements(page_id: str, timer_state: Optional[str]) -> List[Dict[str, Any]]:
    """タイマー状態に応じたボタンセットを返す(3-3)。doneはボタンなし。
    abandoned(放置GCで中断)はNone同様「未着手」として着手ボタンを表示する(C-2)。"""
    if timer_state is None or timer_state == "abandoned":
        # F-6: 未着手カードに「完了」が無かったため、実機で完了報告に到達できなかった
        # (着手はWIP制限で塞がれ、完了ボタンは着手後にしか現れない、という行き止まり)。
        # 遷移検証(pure._validate_transition)も完了処理(_complete_task_flow)も未計測の
        # 完了を許容しており、on_completeは計測データが無ければ完了報告モーダルで
        # 実績を回収する。塞いでいたのは描画だけなので、ここで出す。
        return [
            _card_button("▶ 着手", "start_task", page_id, "primary"),
            _card_button("✅ 完了", "complete_task", page_id),
            _card_button("⚠️ 相談", "consult_task", page_id),
            _card_button("⏳ 延期", "postpone_task", page_id, "danger"),
        ]
    if timer_state == "running":
        return [
            _card_button("☕ 休憩", "pause_task", page_id),
            _card_button("✅ 完了", "complete_task", page_id, "primary"),
            _card_button("⚠️ 相談", "consult_task", page_id),
            _card_button("⏳ 延期", "postpone_task", page_id, "danger"),
        ]
    if timer_state == "paused":
        return [
            _card_button("▶️ 再開", "resume_task", page_id, "primary"),
            _card_button("✅ 完了", "complete_task", page_id, "primary"),
            _card_button("⚠️ 相談", "consult_task", page_id),
            _card_button("⏳ 延期", "postpone_task", page_id, "danger"),
        ]
    return []


def _button_label_hint(timer_state: Optional[str], action_id: str) -> str:
    """1-C: 指定したaction_idのボタンが、現在のtimer_stateで実際にカードへ描画される
    なら、そのボタンのラベル文字列(例: "▶ 着手")を返す。描画されないなら空文字列を
    返す。メッセージ本文でボタン名を直書きするのをやめ、常に実際の描画結果と
    一致させるために使う(描画されていないボタンを本文で案内する事故の防止)。"""
    for element in _card_action_elements("dummy", timer_state):
        if element.get("action_id") == action_id:
            return element["text"]["text"]
    return ""


def build_task_card(
    page_id: str,
    task: TaskExtraction,
    timer_state: Optional[str] = None,
    timer_entry: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    now = datetime.now(ZoneInfo(TIMEZONE))
    blocks: List[Dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"📋 {_truncate(task.task_name, _HEADER_TASK_NAME_MAX_CHARS)}",
                "emoji": True,
            },
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": _truncate(f"*締切:*\n{task.due_date}", _SECTION_FIELD_MAX_CHARS)},
                {"type": "mrkdwn", "text": _truncate(f"*優先度:*\n{task.priority}", _SECTION_FIELD_MAX_CHARS)},
                {
                    "type": "mrkdwn",
                    "text": _truncate(
                        # Phase 3項目3: P1/P2は見積もり必須外のため未設定(None)がありうる。
                        f"*見積もり:*\n{task.estimated_mins}分" if task.estimated_mins is not None else "*見積もり:*\n(任意項目・未設定)",
                        _SECTION_FIELD_MAX_CHARS,
                    ),
                },
                {
                    "type": "mrkdwn",
                    "text": _truncate(
                        # Phase 3項目3: P1/P2は5分着手アクション必須外のため未設定がありうる。
                        f"*5分着手アクション:*\n{task.micro_action}" if task.micro_action else "*5分着手アクション:*\n(任意項目・未設定)",
                        _SECTION_FIELD_MAX_CHARS,
                    ),
                },
                {
                    # F-3: モーダル/自由文で確定させた稼働開始日時がカードに出ておらず、
                    # 「いつから着手する約束だったか」をSlack上で確認できなかった。
                    # 開始時刻の確定は本エージェントの中心機能なので必ず表示する。
                    "type": "mrkdwn",
                    "text": _truncate(
                        f"*稼働開始:*\n{_format_field_value('scheduled_start', task.scheduled_start)}"
                        if task.scheduled_start
                        else "*稼働開始:*\n(未設定)",
                        _SECTION_FIELD_MAX_CHARS,
                    ),
                },
            ],
        },
    ]

    status_line = _timer_status_line(timer_state, timer_entry, now)
    if status_line:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": status_line}})

    actions = _card_action_elements(page_id, timer_state)
    if actions:
        blocks.append({"type": "actions", "elements": actions})

    return blocks


# ---------------------------------------------------------------------------
# Phase 2: LLM自由文のレンダリング層 — 構造化データ→Block Kitの一方向にする
# ---------------------------------------------------------------------------
# LLMが生成する自由文(pm_response等)をSlackへ送る箇所は、すべてこの関数を経由する
# (直接client.chat_postMessage(text=...)を呼ばない)。役割は3つ:
#   1. Markdown→Slack mrkdwn変換(GitHub風太字/表の解釈違い対策、項目1/3)
#   2. 件数表現の機械補正(件数はLLMに数えさせない、項目5)
#   3. 本文3行制限+詳細をcontextブロックへ退避(項目6)
# いずれもBlock Kit(blocks=)経由で送信するため「全Bot出力がBlock Kit経由」を満たす。

def _render_llm_text(raw_text: str, *, actual_count: Optional[int] = None) -> "tuple[str, List[Dict[str, Any]]]":
    """LLM自由文を(fallback用plain text, Block Kit blocks)に変換する。"""
    text = to_slack_mrkdwn(raw_text)
    if actual_count is not None:
        text = correct_count_phrase(text, actual_count)
    body, detail = split_body_and_detail(text)
    blocks: List[Dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": body}}]
    if detail:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": detail}]})
    return text, blocks


def _post_llm_text(
    client, channel: str, thread_ts: str, raw_text: str, *, actual_count: Optional[int] = None
) -> None:
    """LLM自由文をSlackへ投稿する唯一の経路(Phase 2)。

    G-14: Block Kitでの投稿が失敗しても無反応にしない。blocksの組み立ては
    Slack側の制約(要素の文字数上限・ブロック数上限等)に触れうるため、失敗したら
    プレーンテキストで投稿し直す。ここで例外を握らないと、ユーザーには何も
    表示されないまま処理が終わる(サイレント無反応)。"""
    text, blocks = _render_llm_text(raw_text, actual_count=actual_count)
    try:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=blocks)
        return
    except Exception:
        logger.exception("Block Kitでの投稿に失敗しました。プレーンテキストで再送します。")
    try:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    except Exception:
        logger.exception("プレーンテキストでの再送にも失敗しました (channel=%s)", channel)


# ---------------------------------------------------------------------------
# Phase 3項目1/5: `/task` モーダル
# ---------------------------------------------------------------------------
# 実機では登録完了まで 14:28→14:34 の6分を要していた(30分タスクの20%)。
# 5項目+稼働開始を1画面で入力し、1回の送信で登録を完了できるようにする。
# 稼働開始は datepicker + timepicker で受け取り、テキストの日時パースを経由しない
# (「今日(YYYY-MM-DD)何時から?」の決め打ちで日跨ぎを指定できなかった問題も同時に解消)。

TASK_MODAL_CALLBACK_ID = "task_modal"


def _modal_input_block(
    block_id: str, label: str, element: Dict[str, Any], *, optional: bool = False, hint: Optional[str] = None
) -> Dict[str, Any]:
    block: Dict[str, Any] = {
        "type": "input",
        "block_id": block_id,
        "label": {"type": "plain_text", "text": label},
        "element": element,
        "optional": optional,
    }
    if hint:
        block["hint"] = {"type": "plain_text", "text": hint}
    return block


def build_task_modal(
    prefill: Optional[Dict[str, Any]] = None, private_metadata: str = ""
) -> Dict[str, Any]:
    """タスク登録モーダルのviewペイロードを組み立てる。prefillは自由文投稿や
    「修正する」ボタンから渡される初期値(Phase 3項目1: 自由文投稿は
    「モーダルの初期値を埋める」用途に格下げする)。

    5分着手アクションと稼働開始はP2では不要のため`optional: true`にしている。
    優先度別の実際の必須判定は送信時に`pure.validate_task_modal_fields`が行う
    (Slack側のoptionalフラグは優先度に応じて動的に変えられないため、
    サーバー側の検証を正とする)。"""
    p = prefill or {}

    task_name_element: Dict[str, Any] = {
        "type": "plain_text_input",
        "action_id": MODAL_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "例: 講師リスト100件をExcelに作成し完了させる"},
    }
    if p.get("task_name"):
        task_name_element["initial_value"] = str(p["task_name"])

    due_date_element: Dict[str, Any] = {"type": "datepicker", "action_id": MODAL_ACTION_ID}
    if p.get("due_date"):
        due_date_element["initial_date"] = str(p["due_date"])

    priority_options = [
        {"text": {"type": "plain_text", "text": label}, "value": label}
        for label in (PRIORITY_P0, PRIORITY_P1, PRIORITY_P2)
    ]
    priority_element: Dict[str, Any] = {
        "type": "static_select",
        "action_id": MODAL_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "優先度を選択"},
        "options": priority_options,
    }
    if p.get("priority"):
        normalized_priority = normalize_priority(p["priority"])
        for option in priority_options:
            if option["value"] == normalized_priority:
                priority_element["initial_option"] = option
                break

    estimated_element: Dict[str, Any] = {
        "type": "plain_text_input",
        "action_id": MODAL_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "例: 30"},
    }
    if p.get("estimated_mins") is not None:
        estimated_element["initial_value"] = str(p["estimated_mins"])

    micro_element: Dict[str, Any] = {
        "type": "plain_text_input",
        "action_id": MODAL_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "例: Excelを開き1行目に見出しを入力する"},
    }
    if p.get("micro_action"):
        micro_element["initial_value"] = str(p["micro_action"])

    start_date_element: Dict[str, Any] = {"type": "datepicker", "action_id": MODAL_ACTION_ID}
    if p.get("start_date"):
        start_date_element["initial_date"] = str(p["start_date"])
    start_time_element: Dict[str, Any] = {"type": "timepicker", "action_id": MODAL_ACTION_ID}
    if p.get("start_time"):
        start_time_element["initial_time"] = str(p["start_time"])

    return {
        "type": "modal",
        "callback_id": TASK_MODAL_CALLBACK_ID,
        "title": {"type": "plain_text", "text": "タスク登録"},
        "submit": {"type": "plain_text", "text": "登録"},
        "close": {"type": "plain_text", "text": "キャンセル"},
        "private_metadata": private_metadata,
        "blocks": [
            _modal_input_block(MODAL_BLOCK_TASK_NAME, "タスク名", task_name_element),
            _modal_input_block(MODAL_BLOCK_DUE_DATE, "締切日", due_date_element),
            _modal_input_block(MODAL_BLOCK_PRIORITY, "優先度", priority_element),
            _modal_input_block(
                MODAL_BLOCK_ESTIMATED_MINS, "見積もり時間(分)", estimated_element,
                hint="優先度によらず必須です。",
            ),
            _modal_input_block(
                MODAL_BLOCK_MICRO_ACTION, "5分着手アクション", micro_element,
                optional=True, hint="P0では必須です。",
            ),
            _modal_input_block(
                MODAL_BLOCK_START_DATE, "稼働開始日", start_date_element,
                optional=True, hint="P0/P1では必須です。",
            ),
            _modal_input_block(
                MODAL_BLOCK_START_TIME, "稼働開始時刻", start_time_element, optional=True
            ),
        ],
    }


# ---------------------------------------------------------------------------
# Phase 3項目4: 完了報告のモーダル化
# ---------------------------------------------------------------------------
# タイマー計測データがある場合はそれが最も正確なので、モーダルを挟まず即完了する
# (往復を増やさないというPhase 3の目的に沿う)。計測データが無い場合、従来は
# 「⚠️ 計測データが見つからないため実績時間は記録されません」と告げて実績を
# 取り逃していた。そこをモーダルでの数値入力に置き換え、実績を確実に回収する。
#
# 判断: 指示書は「実作業時間(分)」「中断回数」を挙げているが、Notionスキーマに
# 中断回数を保存する先が無い(あるのは Break Mins = 休憩"分")。スキーマは変更
# しない制約があるため、2つ目の入力は「休憩時間(分)」とした。

COMPLETE_MODAL_CALLBACK_ID = "complete_modal"


def build_completion_modal(page_id: str, channel: str, thread_ts: str, task_name: str = "") -> Dict[str, Any]:
    heading = f"「{_truncate(task_name, 60)}」の実績を入力してください。" if task_name else "実績を入力してください。"
    return {
        "type": "modal",
        "callback_id": COMPLETE_MODAL_CALLBACK_ID,
        "title": {"type": "plain_text", "text": "完了報告"},
        "submit": {"type": "plain_text", "text": "完了を記録"},
        "close": {"type": "plain_text", "text": "キャンセル"},
        "private_metadata": json.dumps({"page_id": page_id, "channel": channel, "thread_ts": thread_ts}),
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": heading}},
            _modal_input_block(
                MODAL_BLOCK_ACTUAL_MINS,
                "実作業時間(分)",
                {
                    "type": "plain_text_input",
                    "action_id": MODAL_ACTION_ID,
                    "placeholder": {"type": "plain_text", "text": "例: 80"},
                },
                hint="休憩を除いた、実際に手を動かした時間。",
            ),
            _modal_input_block(
                MODAL_BLOCK_BREAK_MINS,
                "休憩時間(分)",
                {
                    "type": "plain_text_input",
                    "action_id": MODAL_ACTION_ID,
                    "placeholder": {"type": "plain_text", "text": "例: 10"},
                },
                optional=True,
                hint="未入力の場合は「不明」として記録します(0分とは区別されます)。",
            ),
        ],
    }


# ---------------------------------------------------------------------------
# Phase 3項目2: 「尋問」を「推定 + 承認」に置き換える
# ---------------------------------------------------------------------------
# 実機では「14:30から講師リストの作成を行う / 目標は100件 / 30分経ったところで終了」
# から締切・見積が導出可能なのに未確定扱いで再質問していた(観測10)。
# LLMに推定させて仮確定し、ボタン1回の承認で登録できるようにする。
# 推定した項目には必ず推定根拠を併記する(無言で確定しない)。

_FIELD_LABELS = {
    "task_name": "タスク名",
    "due_date": "締切",
    "priority": "優先度",
    "estimated_mins": "見積",
    "micro_action": "5分着手アクション",
    "scheduled_start": "稼働開始",
}

_APPROVAL_FIELD_ORDER = ("task_name", "due_date", "priority", "estimated_mins", "micro_action", "scheduled_start")


def _format_field_value(field: str, value: Any) -> str:
    if value is None or value == "":
        return "未確定"
    if field == "estimated_mins":
        return f"{value}分"
    if field == "scheduled_start":
        parsed = _parse_iso_safe(str(value))
        return parsed.strftime("%Y-%m-%d %H:%M") if parsed else str(value)
    return str(value)


def build_approval_blocks(pending_task: Dict[str, Any], inferred_fields: Dict[str, str]) -> List[Dict[str, Any]]:
    """推定結果の承認カードを組み立てる。推定した項目には推定根拠を併記する
    (Phase 3項目2の必須要件: 推定値を無言で確定しない)。"""
    lines: List[str] = []
    for field in _APPROVAL_FIELD_ORDER:
        if field not in pending_task:
            continue
        value = pending_task.get(field)
        # 必須外で未入力の項目(P1/P2の5分着手アクション等)は、行を増やさないため省く。
        if value in (None, "") and field not in inferred_fields:
            continue
        rendered = f"*{_FIELD_LABELS[field]}:* {_format_field_value(field, value)}"
        rationale = inferred_fields.get(field)
        if rationale:
            rendered += f"  _(推定: {rationale})_"
        lines.append(rendered)

    blocks: List[Dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*以下の内容で登録します。* 推定した項目は根拠を併記しています。"},
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "この内容で登録", "emoji": True},
                    "action_id": "approve_task",
                    "style": "primary",
                    "value": "approve",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "修正する", "emoji": True},
                    "action_id": "modify_task",
                    "value": "modify",
                },
            ],
        },
    ]
    return blocks


def _pending_task_to_modal_prefill(pending_task: Dict[str, Any]) -> Dict[str, Any]:
    """承認カードの「修正する」から開くモーダルの初期値を、確定済み+推定済みの
    値から組み立てる(ユーザーが最初から入力し直さなくて済むようにする)。"""
    prefill = {
        "task_name": pending_task.get("task_name"),
        "due_date": pending_task.get("due_date"),
        "priority": pending_task.get("priority"),
        "estimated_mins": pending_task.get("estimated_mins"),
        "micro_action": pending_task.get("micro_action"),
    }
    start_dt = _parse_iso_safe(pending_task.get("scheduled_start") or "")
    if start_dt:
        prefill["start_date"] = start_dt.strftime("%Y-%m-%d")
        prefill["start_time"] = start_dt.strftime("%H:%M")
    return prefill


# ---------------------------------------------------------------------------
# Thread history helper
# ---------------------------------------------------------------------------

_BOT_USER_ID: Optional[str] = None


def _react_eyes(client, channel: str, ts: str) -> None:
    """activeスレッドへの投稿に👀を付け、エージェントが無反応に見えるのを防ぐ。
    既に押されている場合(already_reacted)は実害がないため無視する。"""
    try:
        client.reactions_add(channel=channel, timestamp=ts, name="eyes")
    except SlackApiError:
        pass


_THREAD_HISTORY_FETCH_LIMIT = 200
_THREAD_HISTORY_MAX_MESSAGES = 40


def _thread_messages(client, channel: str, thread_ts: str) -> "tuple[List, bool]":
    """N-8: Slackのconversations_repliesは既定limit=100のため、has_more/next_cursorで
    ページングして全件取得する。ただしLLMに渡す件数は直近40件までに制限する
    (トークン量の暴走防止)。戻り値の2要素目は40件を超えて切り詰めたかどうか
    (呼び出し元がhandle_task_collection()で強制分解モードに切り替える判断に使う)。"""
    bot_user_id = _BOT_USER_ID or client.auth_test()["user_id"]
    raw_messages: List[Dict[str, Any]] = []
    cursor = None
    while True:
        kwargs: Dict[str, Any] = {"channel": channel, "ts": thread_ts, "limit": _THREAD_HISTORY_FETCH_LIMIT}
        if cursor:
            kwargs["cursor"] = cursor
        resp = client.conversations_replies(**kwargs)
        raw_messages.extend(resp.get("messages", []))
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not resp.get("has_more") or not cursor:
            break

    messages = []
    for m in raw_messages:
        text = m.get("text", "")
        if not text:
            continue
        if m.get("user") == bot_user_id or m.get("bot_id"):
            messages.append(AIMessage(content=text))
        else:
            messages.append(HumanMessage(content=text))

    was_capped = len(messages) > _THREAD_HISTORY_MAX_MESSAGES
    if was_capped:
        messages = messages[-_THREAD_HISTORY_MAX_MESSAGES:]
    return messages, was_capped


# ---------------------------------------------------------------------------
# Card / task snapshot helpers
# ---------------------------------------------------------------------------

def _task_snapshot_from_data(data: Dict[str, Any]) -> TaskExtraction:
    try:
        mins = int(data.get("estimated_mins") or 0)
    except (TypeError, ValueError):
        mins = 0
    return TaskExtraction(
        is_ready=True,
        task_name=data.get("task_name") or "(無題タスク)",
        due_date=data.get("due_date") or "",
        priority=data.get("priority") or "",
        estimated_mins=mins,
        micro_action=data.get("micro_action") or "",
        # F-3: カードに稼働開始を描画するため、Notionの値をそのまま持ち回す。
        scheduled_start=data.get("scheduled_start") or None,
        pm_response="",
    )


def _task_snapshot_from_notion(page_id: str) -> TaskExtraction:
    """カード再描画用に、Notion上の最新値からTaskExtractionを組み立てる
    (延期による締切変更等を再描画に反映するため、stateに二重管理しない)。"""
    return _task_snapshot_from_data(notion.get_task(page_id))


def _current_effective_state(
    page_id: str,
) -> "tuple[Optional[TaskExtraction], Optional[str], Optional[Dict[str, Any]], Optional[str]]":
    """1-C: カード描画(_rerender_card)とリマインダ抑止判定(_process_reminder_entry)が
    共通で使う、単一の状態取得関数。以前はカードがローカルのtimers状態のみを、
    リマインダ抑止判定がNotion Statusのみを別々に参照しており、両者が食い違う
    (例: カードは「作業中」なのにリマインダは「未着手」と通知する)原因になっていた。

    Notionを都度re-fetchし、ローカルのtimers状態をその結果で補正したうえで
    (task_snapshot, timer_state, timer_entry, notion_status) を返す。
    Notion取得自体に失敗した場合は全てNoneを返す(R-5: fail-safe。呼び出し側は
    Noneを「不明」として扱い、未着手と決めつけて誤通知を送らないこと。fail-openに
    倒すと、正常に作業中のタスクへ「未着手」リマインダを誤送信するバグになる)。"""
    try:
        data = notion.get_task(page_id)
    except NotionTaskError:
        logger.exception("状態取得のためのNotion取得に失敗しました (page_id=%s)", page_id)
        return None, None, None, None

    task = _task_snapshot_from_data(data)
    notion_status = data.get("status")

    with state_lock():
        timer_entry = STATE.get("timers", {}).get(page_id)
    timer_state = timer_entry.get("state") if timer_entry else None

    # Notion側が正としつつ、明らかに矛盾するローカルのtimer状態を表示・判定上だけ補正する
    # (実データのsegments等は書き換えない。R-7と同型の補正パターン)。
    if notion_status == STATUS_DONE and timer_state not in (None, "done"):
        timer_state = "done"
    elif notion_status in (STATUS_READY, STATUS_BLOCKED, STATUS_DEFERRED) and timer_state in ("running", "paused"):
        timer_state = None

    return task, timer_state, timer_entry, notion_status


def _rerender_card(client, page_id: str) -> None:
    """timers[page_id]に記録済みのchannel/message_tsを使い、カードを現在の状態で再描画する。"""
    with state_lock():
        timer_entry = STATE.get("timers", {}).get(page_id)
    if not timer_entry or not timer_entry.get("message_ts"):
        logger.warning("カード再描画: timersにpage_id %r の描画先情報が見つかりません", page_id)
        return
    task, timer_state, timer_entry, _notion_status = _current_effective_state(page_id)
    if task is None:
        raise NotionTaskError(f"カード再描画のための状態取得に失敗しました: {page_id}", code="transport_error")
    client.chat_update(
        channel=timer_entry["channel"],
        ts=timer_entry["message_ts"],
        blocks=build_task_card(page_id, task, timer_state=timer_state, timer_entry=timer_entry),
    )


# ---------------------------------------------------------------------------
# Start-time scheduling helpers (Phase 3-1)
# _time_block_for_hour / _validate_start_datetime / _normalize_schedule_interval /
# DEFAULT_ESTIMATED_MINS_FOR_COLLISION は pure.py からimport済み(R-1)。
# ---------------------------------------------------------------------------

def _find_schedule_conflict(candidate_start: datetime, candidate_mins: Optional[int]) -> Optional[Dict[str, Any]]:
    """開始時刻の衝突検知(3-1-B / C-4-b)。境界の一致(前タスクの終了=新タスクの開始)は衝突としない。
    判定対象は「Notionの未完了タスク」と「pending_writes内のcreate_task」の和集合
    (Notion未反映のキュー中タスクも衝突判定に含める)。"""
    candidate_end = candidate_start + timedelta(
        minutes=candidate_mins or DEFAULT_ESTIMATED_MINS_FOR_COLLISION
    )

    intervals: List[Dict[str, Any]] = []
    try:
        for t in notion.get_scheduled_tasks():
            interval = _normalize_schedule_interval(t.get("scheduled_start"), t.get("estimated_mins"), t.get("task_name"))
            if interval:
                intervals.append(interval)
    except NotionTaskError:
        logger.exception("時間帯衝突チェックのためのNotion取得に失敗しました。Notion側の判定をスキップします。")

    with state_lock():
        pending_snapshot = list(STATE.get("pending_writes", {}).values())
    for entry in pending_snapshot:
        if entry.get("op") != "create_task":
            continue
        payload = entry.get("payload", {})
        interval = _normalize_schedule_interval(
            payload.get("scheduled_start"), payload.get("estimated_mins"), payload.get("task_name")
        )
        if interval:
            intervals.append(interval)

    for interval in intervals:
        if candidate_start < interval["end"] and interval["start"] < candidate_end:
            return interval
    return None


# ---------------------------------------------------------------------------
# WIP limit (Phase 3-2-A)
# ---------------------------------------------------------------------------

def _timer_last_activity(entry: Dict[str, Any]) -> Optional[datetime]:
    """running/pausedタイマーの「最後に動いた時刻」を返す(放置判定の共通軸)。"""
    state = entry.get("state")
    if state == "running":
        return _parse_iso_safe(entry.get("current_start"))
    if state == "paused":
        return _parse_iso_safe(entry.get("paused_at"))
    return None


def _is_timer_abandoned(entry: Dict[str, Any], now: datetime) -> bool:
    """running/pausedのまま_LONG_RUNNING_THRESHOLD_HOURSを超えて放置されているか。"""
    if entry.get("state") not in ("running", "paused"):
        return False
    last_activity = _timer_last_activity(entry)
    if not last_activity:
        return False
    return (now - last_activity).total_seconds() >= _LONG_RUNNING_THRESHOLD_HOURS * 3600


def _reap_if_abandoned(page_id: str, now: datetime) -> bool:
    """放置タイマーであればその場でabandoned化する(Slack通知は行わない軽量版)。
    通知付きのフルGCは_gc_long_running_timersが担当するが、そちらは定期実行に
    依存するため、ボタン押下経路からも呼べるこの関数でロック解除を保証する。"""
    with state_lock():
        entry = STATE.get("timers", {}).get(page_id)
        if not entry or not _is_timer_abandoned(entry, now):
            return False
        _timer_abandon(entry, now)
        _save_state(STATE)
    logger.info("放置タイマーをオンデマンドで中断しました (page_id=%s)", page_id)
    return True


def _claim_wip_slot(
    page_id: str, now: datetime
) -> "tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]":
    """G-11: WIP枠の確保(check-and-act)を1つのロック区間で不可分に行う。

    従来は `_find_wip_conflict` がロック内でスナップショットを取ってすぐ解放し、
    その後 `notion.get_task` を挟んでから `on_start` が改めてロックを取って
    `_timer_start` していた。check と act の間でロックが途切れるため、
    MAX_CONCURRENT_TASKS=1 でも2つのボタン押下が同時に「runningなし」を見て
    両方通り、runningタイマーが2本になっていた。

    `_find_wip_conflict`(Notion問い合わせを伴う事前チェック)は残したまま、
    最終判定をここへ集約する。ここではNotionに問い合わせない — ロック内で
    ネットワークI/Oを行わないため(G-10と同じ理由)。

    戻り値: (確保できたか, 直前の状態のコピー(解放用), 衝突相手の情報)
    """
    with state_lock():
        timers = STATE.setdefault("timers", {})
        active = [
            (pid, entry)
            for pid, entry in timers.items()
            if pid != page_id and entry.get("state") in ("running", "paused")
        ]
        if len(active) >= MAX_CONCURRENT_TASKS:
            pid, entry = active[0]
            conflict = {
                "page_id": pid,
                "task_name": entry.get("task_name") or "(不明なタスク)",
                "elapsed_mins": round(_timer_elapsed_seconds(entry, now) / 60),
                "channel": entry.get("channel"),
                "thread_ts": entry.get("thread_ts"),
                "state": entry.get("state"),
            }
            return False, None, conflict

        entry = timers.setdefault(page_id, {})
        previous = {k: (list(v) if isinstance(v, list) else v) for k, v in entry.items()}
        _timer_start(entry, now)
        _save_state(STATE)
        return True, previous, None


def _release_wip_claim(page_id: str, previous: Optional[Dict[str, Any]]) -> None:
    """G-11: Notion書き込みが失敗/キュー投入された場合に、確保した枠を戻す。
    ローカル状態だけの巻き戻しなので外部への副作用は無い
    (「Notion書き込みの成功が確定してからローカル状態を変える」原則を、
    確保→書き込み→確定 の順序で満たすための復路)。"""
    with state_lock():
        timers = STATE.setdefault("timers", {})
        if previous:
            timers[page_id] = previous
        else:
            timers.pop(page_id, None)
        _save_state(STATE)


def _find_wip_conflict(exclude_page_id: str, now: datetime) -> Optional[Dict[str, Any]]:
    """running/pausedの他タスクがMAX_CONCURRENT_TASKS件以上あれば、その1件の情報を返す。
    N-3/R-7: WIP制限はローカルtimersを根拠にする例外(Notionには「同時進行数」の概念がない)
    だが、候補が見つかった場合のみNotion側の実ステータスを確認し、既にDoneなら
    timersエントリをdoneに補正してから次の候補を評価する(record_completionの
    キュー投入後にプロセスが落ちた等でtimerがrunning/pausedのまま残るケースに対応)。
    確認は衝突候補が見つかったときだけ行い、毎回全タイマーには問い合わせない。"""
    with state_lock():
        timers_snapshot = {pid: dict(entry) for pid, entry in STATE.get("timers", {}).items()}
    active = [
        (pid, entry)
        for pid, entry in timers_snapshot.items()
        if pid != exclude_page_id and entry.get("state") in ("running", "paused")
    ]
    if len(active) < MAX_CONCURRENT_TASKS:
        return None

    for pid, entry in active:
        # F-1: スケジューラのGC(_gc_long_running_timers)は24時間間隔のため、
        # プロセスが24時間より短い周期で再起動されると一度も走らない。
        # 実機で9日以上前のrunningタイマーが残り、以後すべての着手をブロックしていた。
        # ボタン押下のたびにここで期限切れタイマーを回収し、スケジューラの有無に
        # 依存せずロックが自動解除されるようにする。
        if _reap_if_abandoned(pid, now):
            continue
        try:
            actual_status = notion.get_task(pid)["status"]
        except NotionTaskError:
            logger.exception(
                "WIP判定のためのNotion確認に失敗しました (page_id=%s)。不明なら通さない方針で衝突ありとして扱います。",
                pid,
            )
            return {
                "page_id": pid,
                "task_name": entry.get("task_name") or "(不明なタスク)",
                "elapsed_mins": round(_timer_elapsed_seconds(entry, now) / 60),
                "channel": entry.get("channel"),
                "thread_ts": entry.get("thread_ts"),
                "state": entry.get("state"),
            }
        if actual_status == STATUS_DONE:
            with state_lock():
                t = STATE.get("timers", {}).get(pid)
                if t:
                    t["state"] = "done"
                    _save_state(STATE)
            continue
        return {
            "page_id": pid,
            "task_name": entry.get("task_name") or "(不明なタスク)",
            "elapsed_mins": round(_timer_elapsed_seconds(entry, now) / 60),
            "channel": entry.get("channel"),
            "thread_ts": entry.get("thread_ts"),
            "state": entry.get("state"),
        }
    return None


# ---------------------------------------------------------------------------
# Reminders — polling design (Phase 3-1 / 3-1-A)
# state.json の "reminders" セクションを1分間隔ジョブが走査して処理する。
# APScheduler の個別DateTriggerジョブは使わず、Phase1のstate_lock()/アトミック書き込みに
# 完全に乗せることで、再起動復元・追跡ジョブの動的追加・キャンセルを単一の仕組みで扱う。
# ---------------------------------------------------------------------------

_CHASE_ESCALATION_MINUTES = {"chase15": 15, "chase30": 30}
# R-5: 状態取得(Notion)が一時的に失敗した際、fail-openで「未着手」誤通知を送らず
# この分数だけ遅らせて再試行する(_process_reminder_entry参照)。
_REMINDER_STATUS_RETRY_MINUTES = 5


def _parse_iso_safe(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _schedule_start_reminder(
    *, page_id: str, channel: str, thread_ts: str, task_name: str, micro_action: str, run_at: datetime
) -> None:
    job_id = f"reminder:{page_id}"
    with state_lock():
        STATE.setdefault("reminders", {})[job_id] = {
            "kind": "start_reminder",
            "page_id": page_id,
            "channel": channel,
            "thread_ts": thread_ts,
            "task_name": task_name,
            "micro_action": micro_action,
            "run_at": run_at.isoformat(),
        }
        _save_state(STATE)


def cancel_task_jobs(page_id: str) -> None:
    """該当タスクに紐づく未発火のリマインド/追跡ジョブ(reminder:{page_id}とその_chase15/_chase30)を
    すべて削除する(3-1-A / C-3)。着手・完了・延期承認の3箇所からのみ呼ぶこと
    (個別にreminders/pending_writesを直接削除しないこと)。"""
    with state_lock():
        reminders = STATE.get("reminders", {})
        to_delete = [jid for jid, entry in reminders.items() if entry.get("page_id") == page_id]
        for jid in to_delete:
            del reminders[jid]
        if to_delete:
            _save_state(STATE)


def _process_reminder_entry(
    client, job_id: str, entry: Dict[str, Any], now: datetime, *, is_startup_recovery: bool = False
) -> None:
    page_id = entry.get("page_id")  # C-4-a: create_taskがpending_writes中はNoneのことがある
    channel = entry["channel"]
    thread_ts = entry["thread_ts"]
    task_name = entry.get("task_name", "(不明なタスク)")
    kind = entry.get("kind")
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

    if page_id is None:
        # Notion登録がまだ保留中のため、ステータス確認はスキップして「未着手」扱いにする。
        already_started = False
    else:
        # 1-C: カード描画と同じ単一の状態取得関数を経由する。
        _task, _timer_state, _timer_entry, notion_status = _current_effective_state(page_id)
        if notion_status is None:
            # R-5: fail-safe。判定不能な状態で「未着手」と決めつけて誤通知を送らず、
            # 数分後に再試行する(pop/送信のいずれも行わずここで打ち切る)。
            logger.warning(
                "リマインド抑止判定: page_id=%s のNotionステータスが取得できないため、"
                "送信を保留し%d分後に再試行します",
                page_id,
                _REMINDER_STATUS_RETRY_MINUTES,
            )
            with state_lock():
                r = STATE.get("reminders", {}).get(job_id)
                if r is not None:
                    r["run_at"] = (now + timedelta(minutes=_REMINDER_STATUS_RETRY_MINUTES)).isoformat()
                    _save_state(STATE)
            return
        already_started = notion_status in (STATUS_DONE, STATUS_IN_PROGRESS)

    if kind == "start_reminder":
        if not already_started:
            prefix = "⚠️ 稼働開始時刻を過ぎています。\n" if is_startup_recovery else ""
            pending_note = (
                "\n（※ Notionへの登録が保留中です。着手ボタンは登録完了後に有効になります）"
                if page_id is None
                else ""
            )
            start_label = _button_label_hint(None, "start_task")
            action_hint = f"今すぐカードの「{start_label}」を押して開始してください。" if start_label else "今すぐ着手してください。"
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                blocks=task_notification_blocks(page_id, task_name, kind) if page_id else None,
                text=(
                    f"{prefix}⏰ *稼働開始時刻です* — 「{task_name}」\n"
                    f"最初の一歩: {entry.get('micro_action', '')}\n"
                    f"{action_hint}"
                    f"5分以内に上記アクションを実行すること。{pending_note}"
                ),
            )
            for chase_kind, minutes in _CHASE_ESCALATION_MINUTES.items():
                if not policy.allows(chase_kind):
                    continue
                chase_job_id = f"{job_id}_{chase_kind}"
                with state_lock():
                    STATE.setdefault("reminders", {})[chase_job_id] = {
                        "kind": chase_kind,
                        "page_id": page_id,
                        "channel": channel,
                        "thread_ts": thread_ts,
                        "task_name": task_name,
                        "run_at": (now + timedelta(minutes=minutes)).isoformat(),
                    }
                    _save_state(STATE)
    elif kind in _CHASE_ESCALATION_MINUTES:
        if not already_started:
            if kind == "chase15":
                start_label = _button_label_hint(None, "start_task")
                action_hint = f"今すぐ「{start_label}」を押すか、" if start_label else "今すぐ着手するか、"
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                blocks=task_notification_blocks(page_id, task_name, kind) if page_id else None,
                    text=(
                        f"⚠️ 予定時刻から15分経過。着手されていません。{action_hint}"
                        "着手できない理由をこのスレッドに報告してください。"
                    ),
                )
            elif kind == "chase30":
                # C-4-a: page_idがまだ無い(Notion登録が保留中)場合はBlocked化をスキップし通知のみ。
                # C-5: block_task()が既にBlocked済みなら何もしない(_patrol_overdueとの二重アラート防止)。
                blocked = page_id is not None and standup_scheduler.block_task(
                    notion, client, CHANNEL_ALERTS_ID, page_id, "予定時刻から30分未着手", task_name
                )
                status_note = "Notionのステータスを`Blocked`に変更しました。" if blocked else ""
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                blocks=task_notification_blocks(page_id, task_name, kind) if page_id else None,
                    text=(
                        f"🚨 予定時刻から30分経過。宣言した稼働開始時刻を守れていません。{status_note}"
                    ),
                )

    with state_lock():
        STATE.get("reminders", {}).pop(job_id, None)
        _save_state(STATE)


# G-2: 同一エントリがこの回数を超えて失敗したら退避する(無限クラッシュループの遮断)。
_REMINDER_MAX_FAILURES = 3


def _due_reminders(now: datetime) -> "List[tuple[str, Dict[str, Any]]]":
    with state_lock():
        return [
            (jid, dict(entry))
            for jid, entry in STATE.get("reminders", {}).items()
            if (_parse_iso_safe(entry.get("run_at")) or now) <= now
        ]


def _handle_reminder_failure(client, job_id: str, error: Exception) -> None:
    """G-2: リマインダ1件の失敗を記録し、閾値を超えたら退避する。

    `_process_reminder_entry` はエントリのpopを最後(chat_postMessageの後)に行うため、
    投稿が恒久的に失敗する(チャンネルがアーカイブ/削除された等)とエントリが残り続け、
    毎分同じ場所で例外を出す。さらに起動時掃引はSocket Mode接続前に走るので、
    捕捉しないとプロセスが起動できないまま再起動を繰り返す。"""
    logger.exception("リマインダ処理に失敗しました (job_id=%s)", job_id)
    with state_lock():
        entry = STATE.get("reminders", {}).get(job_id)
        if entry is None:
            return  # 既に処理・削除済み
        failures = entry.get("failures", 0) + 1
        entry["failures"] = failures
        entry["last_error"] = f"{type(error).__name__}: {error}"
        quarantined = failures > _REMINDER_MAX_FAILURES
        if quarantined:
            STATE["reminders"].pop(job_id, None)
            STATE.setdefault("failed_reminders", {})[job_id] = entry
        _save_state(STATE)

    if not quarantined:
        return
    try:
        client.chat_postMessage(
            channel=CHANNEL_ALERTS_ID,
            text=(
                f"🚨 リマインダ `{job_id}` が{_REMINDER_MAX_FAILURES}回を超えて失敗したため退避しました。\n"
                f"タスク: {entry.get('task_name', '(不明)')} / 送信先: {entry.get('channel')}\n"
                f"最後のエラー: {entry.get('last_error')}"
            ),
        )
    except Exception:
        logger.exception("リマインダ退避の通知送信に失敗しました (job_id=%s)", job_id)


def _process_due_reminders(client) -> None:
    """1分間隔のポーリングジョブ。run_atを過ぎたremindersエントリを処理する。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    for job_id, entry in _due_reminders(now):
        try:
            _process_reminder_entry(client, job_id, entry, now)
        except Exception as e:
            # G-2: 1件の失敗で後続のリマインダを巻き添えにしない。
            _handle_reminder_failure(client, job_id, e)


def _run_startup_reminder_sweep(client) -> None:
    """起動直後に1回だけ呼び出す。過去のrun_atを持つエントリを遅延通知として即時処理する。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    for job_id, entry in _due_reminders(now):
        try:
            _process_reminder_entry(
                client, job_id, entry, now, is_startup_recovery=(entry.get("kind") == "start_reminder")
            )
        except Exception as e:
            # G-2: 起動時掃引の失敗がmain()を殺すと、Socket Modeに繋がる前に落ちて
            # Slackから何をしても復旧できなくなる。必ずここで止める。
            _handle_reminder_failure(client, job_id, e)


# ---------------------------------------------------------------------------
# Healthcheck heartbeat (Phase 4-3)
# HTTPサーバーを持たないため、Dockerの HEALTHCHECK はこのファイルの新しさで判定する。
# Socket Modeの接続自体は張れていてもスケジューラスレッドが死んでいるケースを検知するため、
# スケジュールジョブとして定期的に更新する(プロセスが生きているだけでは更新されない)。
# ---------------------------------------------------------------------------

def _write_heartbeat() -> None:
    try:
        (STATE_DIR / "heartbeat").write_text(datetime.now(ZoneInfo(TIMEZONE)).isoformat(), encoding="utf-8")
    except OSError:
        logger.exception("ハートビートファイルの書き込みに失敗しました")


# ---------------------------------------------------------------------------
# Long-running / long-break guards (Phase 3-2)
# ---------------------------------------------------------------------------

_BREAK_ALERT_THRESHOLD_MINUTES = 30
_LONG_RUNNING_THRESHOLD_HOURS = 24


def _check_long_breaks(client) -> None:
    policy = _notification_policy()
    if not policy.allows("long_break") or not policy.is_working(datetime.now(ZoneInfo(TIMEZONE))):
        return
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        timers_snapshot = {pid: dict(entry) for pid, entry in STATE.get("timers", {}).items()}
    for page_id, entry in timers_snapshot.items():
        if entry.get("state") != "paused" or entry.get("break_alerted"):
            continue
        break_minutes = _timer_current_break_seconds(entry, now) / 60
        if break_minutes < _BREAK_ALERT_THRESHOLD_MINUTES:
            continue
        client.chat_postMessage(
            channel=CHANNEL_ALERTS_ID,
            text=(
                f"🚨 「{entry.get('task_name', '(不明なタスク)')}」の休憩が"
                f"{round(break_minutes)}分経過しています。再開または完了を促してください。"
            ),
        )
        with state_lock():
            t = STATE.get("timers", {}).get(page_id)
            if t:
                t["break_alerted"] = True
                _save_state(STATE)


def _gc_long_running_timers(client) -> None:
    """C-2: running/pausedのまま24時間以上放置されたタイマーをabandoned化する。
    WIP制限(_find_wip_conflict)はrunning/pausedのみを対象とするため、abandoned化により
    ロックが自動解除される。放置していた時間はActual Minsに加算しない
    (_timer_abandon が進行中セグメントを破棄するため)。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        timers_snapshot = {pid: dict(entry) for pid, entry in STATE.get("timers", {}).items()}
    for page_id, entry in timers_snapshot.items():
        state = entry.get("state")
        if state not in ("running", "paused"):
            continue
        if not _is_timer_abandoned(entry, now):
            continue

        # G-8: スナップショット取得からここまでの間にユーザーが[完了]や[着手]を
        # 押している可能性がある。block_task側にもDoneガードを入れたが、そもそも
        # 対象外になったタイマーへBlocked化を試みないよう手前でも再確認する。
        with state_lock():
            live = STATE.get("timers", {}).get(page_id)
        if not live or live.get("state") not in ("running", "paused"):
            logger.info("放置GC: page_id=%s は判定後に状態が変わったためスキップします", page_id)
            continue

        task_name = entry.get("task_name", "(不明なタスク)")
        policy = _notification_policy()
        should_notify = policy.allows("long_break") and policy.is_working(now)
        blocked = standup_scheduler.block_task(notion, client, CHANNEL_ALERTS_ID, page_id, "24時間放置", task_name, notify=should_notify)
        if not blocked:
            # 既にBlockedならアラートは重複させない(C-5)が、放置状態自体は解除する。
            logger.info("放置GC: page_id=%s は既にBlocked済みのためアラートはスキップします", page_id)

        with state_lock():
            t = STATE.get("timers", {}).get(page_id)
            if t and t.get("state") in ("running", "paused"):
                _timer_abandon(t, now)
                _save_state(STATE)

        # 1-C: abandoned化した直後にカードを再描画しないと、ボタン集合が古いまま
        # (例: 「☕休憩」「✅完了」のまま)残り、次の案内文が指すボタンと食い違う。
        _rerender_card(client, page_id)

        thread_ts = entry.get("thread_ts")
        channel = entry.get("channel")
        if channel and thread_ts and should_notify:
            start_label = _button_label_hint("abandoned", "start_task")
            action_hint = f"再着手する場合は「{start_label}」を押してください" if start_label else "再着手する場合はカードから操作してください"
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=(
                    f"⚠️ 「{task_name}」が{_LONG_RUNNING_THRESHOLD_HOURS}時間以上放置されています。"
                    f"タイマーを中断しました。{action_hint}"
                    "(過去の作業実績は保持されます)。"
                ),
            )


# ---------------------------------------------------------------------------
# Task collection flow
# ---------------------------------------------------------------------------

def _handle_decomposition_mode(client, channel: str, thread_ts: str, key: str, history: List) -> None:
    """3回差し戻し後の分解モード(2-10)。譲歩ではなく粒度への介入としてトーンは緩めない。"""
    system = SystemMessage(content=PM_PERSONA + "\n\n" + _now_context() + "\n\n" + _DECOMPOSE_INSTRUCTIONS)
    decomposition: TaskDecomposition = _invoke_structured(TaskDecomposition, decomposer, [system] + history)
    _post_llm_text(client, channel, thread_ts, decomposition.pm_response, actual_count=len(decomposition.subtasks))
    with state_lock():
        STATE[key] = {"stage": "collecting", "clarify_count": 0, "updated_at": _iso_now()}
        _save_state(STATE)


def handle_task_collection(client, channel: str, thread_ts: str, key: str, user_id: str) -> None:
    history, history_capped = _thread_messages(client, channel, thread_ts)
    with state_lock():
        clarify_count = STATE.get(key, {}).get("clarify_count", 0)

    # N-8: 40往復を超えても確定しないスレッドは、粒度に問題があるとみなし強制的に
    # 分解モードへ切り替える(clarify_countの閾値に達していなくても)。
    if clarify_count >= _CLARIFY_DECOMPOSE_THRESHOLD or history_capped:
        _handle_decomposition_mode(client, channel, thread_ts, key, history)
        return

    system = SystemMessage(content=PM_PERSONA + "\n\n" + _now_context())
    result: TaskExtraction = _invoke_structured(TaskExtraction, extractor, [system] + history)

    if not result.is_ready:
        # F-5: 差し戻し時に自由文で答えさせるだけだと、確定までの往復が読めない
        # (実機では推定値まで出しているのにボタンが無く、テキストで再申告させていた)。
        # そこまでに判明している値を保持し、モーダルを開くボタンを必ず添えることで、
        # 「1クリック + 1送信」で必ず登録まで到達できる逃げ道を用意する。
        partial_task = {
            "task_name": result.task_name,
            "due_date": result.due_date,
            "priority": result.priority,
            "estimated_mins": result.estimated_mins,
            "micro_action": result.micro_action,
            "scheduled_start": result.scheduled_start,
        }
        text, blocks = _render_llm_text(
            result.pm_response, actual_count=len(result.missing_or_vague_fields)
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "フォームで入力して登録", "emoji": True},
                        "action_id": "open_task_modal",
                        "value": "open",
                    }
                ],
            }
        )
        with state_lock():
            STATE[key] = {
                "stage": "collecting",
                "clarify_count": clarify_count + 1,
                "partial_task": partial_task,
                "updated_at": _iso_now(),
            }
            _save_state(STATE)
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=blocks)
        return

    # 必須項目が確定 → 推定を含む場合は承認を取り、含まない場合はそのまま次へ進む。
    pending_task = {
        "task_name": result.task_name,
        "due_date": result.due_date,
        "priority": result.priority,
        "estimated_mins": result.estimated_mins,
        "micro_action": result.micro_action,
        "scheduled_start": result.scheduled_start,
        "pm_feedback": result.pm_response,
    }

    # Phase 3項目2: 推定で補った項目がある場合は、無言で確定せず承認を取る。
    inferred = {k: v for k, v in (result.inferred_fields or {}).items() if k in _FIELD_LABELS}
    if inferred:
        with state_lock():
            STATE[key] = {
                "stage": "awaiting_approval",
                "pending_task": pending_task,
                "inferred_fields": inferred,
                "updated_at": _iso_now(),
                "expires_at": _awaiting_expires_at(),
            }
            _save_state(STATE)
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text="以下の内容で登録します。推定した項目は根拠を併記しています。",
            blocks=build_approval_blocks(pending_task, inferred),
        )
        return

    _proceed_after_task_confirmed(client, channel, thread_ts, key, user_id, pending_task)


_START_TIME_PROMPT = (
    "登録の前に、いつから着手するか確定させます。具体的な開始日時を今すぐ申告してください。"
    "「あとで」等の曖昧な回答は却下します。"
)


def _proceed_after_task_confirmed(
    client, channel: str, thread_ts: str, key: str, user_id: str, pending_task: Dict[str, Any]
) -> None:
    """必須項目が確定した(承認済みを含む)タスクを次の段階へ進める共通処理。

    Phase 3項目1/3の要点:
      - 稼働開始が既に判明していれば、そのまま登録まで一気に完了させる
        (実機で6分かかっていた往復を潰す)
      - 稼働開始が未確定でもP2は稼働開始が必須でないため、そのまま登録する
      - P0/P1で稼働開始が未確定の場合のみ、従来通り開始時刻の確定フェーズへ進む
    """
    now = datetime.now(ZoneInfo(TIMEZONE))
    start_dt = _parse_iso_safe(pending_task.get("scheduled_start") or "")
    if start_dt is not None and start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=ZoneInfo(TIMEZONE))

    if start_dt is not None:
        # 推定・申告された開始時刻が使えない場合は、確定フェーズへ落として
        # ユーザーに指定し直させる(黙って別の時刻に丸めない)。
        blocker = _validate_start_datetime(start_dt, pending_task.get("due_date"), now)
        if blocker is None:
            if start_dt <= now:
                conflict = _find_wip_conflict("", now)
                blocker = (
                    f"「{conflict['task_name']}」が進行中です(経過 {conflict['elapsed_mins']}分)。"
                    if conflict
                    else None
                )
            else:
                conflict = _find_schedule_conflict(start_dt, pending_task.get("estimated_mins"))
                blocker = (
                    f"その時間帯は「{conflict['task_name']}」で埋まっています。" if conflict else None
                )
        if blocker is not None:
            logger.info("稼働開始時刻をそのまま採用できないため確定フェーズへ移行します: %s", blocker)
            pending_task = {**pending_task, "scheduled_start": None}
            start_dt = None
            _post_llm_text(client, channel, thread_ts, f"⚠️ {blocker}")

    if start_dt is not None:
        is_past_start = start_dt <= now
        _register_new_task(
            client, channel, thread_ts, key, user_id, pending_task, start_dt, is_past_start,
            _time_block_for_hour(start_dt.hour),
        )
        return

    if not requires_scheduled_start(pending_task.get("priority")):
        # P2は稼働開始が必須ではないため、着手予定を立てずに登録して完了する。
        _register_new_task(client, channel, thread_ts, key, user_id, pending_task, None, False, None)
        return

    with state_lock():
        STATE[key] = {
            "stage": "awaiting_start_time",
            "pending_task": pending_task,
            "updated_at": _iso_now(),
            "expires_at": _awaiting_expires_at(),
        }
        _save_state(STATE)
    # 判断(重複プロンプト解消、方針A): 開始時刻確認は定型フェーズであり、
    # タスク内容への指摘を必要としない。LLM自由文はここでは表示せず固定文のみ。
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=_START_TIME_PROMPT,
        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": _START_TIME_PROMPT}}],
    )


def _clear_awaiting_on_registration_failure(key: str, channel: str, thread_ts: str, client, error: NotionTaskError) -> None:
    """1-A項目2: Notion登録が例外で落ちた場合、awaiting_*に無期限に留め続けない。
    明示的に失敗を通知したうえで会話状態をクリアする(次の投稿でhandle_task_collection
    から仕切り直せるようにする)。"""
    with state_lock():
        STATE.pop(key, None)
        _save_state(STATE)
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=(
            f"⚠️ Notionへの登録処理に失敗しました。\n詳細: {error}\n"
            "入力待ち状態を解除しました。お手数ですが、タスク内容をもう一度投稿し直してください。"
        ),
    )


def handle_start_time_reply(client, channel: str, thread_ts: str, key: str, text: str, user_id: str) -> None:
    """稼働開始時刻の確認(Phase 3-1)。時刻が確定したらNotion登録・カード投稿・リマインド登録まで行う。
    C-3: 延期承認後の再宣言(existing_page_id指定あり)の場合は、既存ページのScheduled Start/Time
    Blockのみを更新し、新規ページ作成やカード再投稿は行わない。

    1-A項目4: 過去の開始時刻は却下せず「すでに着手済み」として受理する
    (Notion登録済み側はStatus=In Progress+ローカルタイマーrunning、新規側は
    Status=In Progressで作成し、いずれもリマインドは予約しない)。"""
    with state_lock():
        pending_task = STATE[key]["pending_task"]
        existing_page_id = STATE[key].get("existing_page_id")

    history, _history_capped = _thread_messages(client, channel, thread_ts)
    system = SystemMessage(content=PM_PERSONA + "\n\n" + _now_context() + "\n\n" + _START_TIME_INSTRUCTIONS)
    result: StartTimeExtraction = _invoke_structured(
        StartTimeExtraction, start_time_extractor, [system] + history
    )

    if not result.is_confirmed or not result.start_datetime:
        _post_warning_or_escape(client, channel, thread_ts, key, result.pm_response)
        return  # stage stays "awaiting_start_time"

    try:
        start_dt = datetime.fromisoformat(result.start_datetime)
    except ValueError:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text="⚠️ 開始日時の形式が不正です。具体的な日時を指定し直してください。",
        )
        return
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=ZoneInfo(TIMEZONE))

    now = datetime.now(ZoneInfo(TIMEZONE))
    reject_reason = _validate_start_datetime(start_dt, pending_task.get("due_date"), now)
    if reject_reason:
        _post_warning_or_escape(client, channel, thread_ts, key, f"⚠️ {reject_reason}")
        return

    is_past_start = start_dt <= now
    time_block = _time_block_for_hour(start_dt.hour)

    if is_past_start:
        # 未来スケジュールの衝突チェックは対象外。代わりに「同時進行1件まで」のWIP制限を
        # 確認する(ボタンでの▶着手と同じ制約)。
        conflict = _find_wip_conflict(existing_page_id or "", now)
        if conflict:
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=(
                    f"⚠️ 「{conflict['task_name']}」が進行中です(経過 {conflict['elapsed_mins']}分)。"
                    "着手できるのは1件のみ。完了させるか、休憩に切り替えてから再度宣言してください。"
                ),
            )
            return
    else:
        conflict = _find_schedule_conflict(start_dt, pending_task.get("estimated_mins"))
        if conflict:
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=(
                    f"⚠️ その時間帯は「{conflict['task_name']}」"
                    f"({conflict['start'].strftime('%H:%M')}〜{conflict['end'].strftime('%H:%M')})で"
                    "埋まっています。二重に予定を入れることは認めません。"
                    "別の時刻を指定するか、既存タスクを先に片付けてください。"
                ),
            )
            return

    if existing_page_id:
        if is_past_start:
            # すでに着手済みとして受理する: Status=In Progress + ローカルタイマーrunning。
            try:
                _write_or_queue(
                    "update_status",
                    {"page_id": existing_page_id, "status": STATUS_IN_PROGRESS},
                    channel,
                    thread_ts,
                    lambda: notion.update_status(existing_page_id, STATUS_IN_PROGRESS),
                )
            except NotionTaskError as e:
                _clear_awaiting_on_registration_failure(key, channel, thread_ts, client, e)
                return
            with state_lock():
                STATE[key] = {"stage": "active", "page_id": existing_page_id, "updated_at": _iso_now()}
                timer = STATE.setdefault("timers", {}).setdefault(existing_page_id, {})
                _timer_start(timer, start_dt)
                _save_state(STATE)
            cancel_task_jobs(existing_page_id)
            # 判断(重複プロンプト解消、方針A): 着手確定は定型フェーズ。result.pm_response
            # (LLM自由文)は表示せず、固定文のみを表示する。
            already_started_text = f"▶ {start_dt.strftime('%H:%M')}からすでに着手済みとして記録しました。"
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=already_started_text,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": already_started_text}}],
            )
            _rerender_card(client, existing_page_id)
            return

        # C-3: 延期承認後の再宣言(未来時刻)。新規ページは作らず、既存ページのスケジュールだけ更新する。
        try:
            _write_or_queue(
                "update_scheduled_start",
                {"page_id": existing_page_id, "scheduled_start": start_dt.isoformat(), "time_block": time_block},
                channel,
                thread_ts,
                lambda: notion.update_scheduled_start(existing_page_id, start_dt.isoformat(), time_block),
            )
        except NotionTaskError as e:
            _clear_awaiting_on_registration_failure(key, channel, thread_ts, client, e)
            return
        with state_lock():
            STATE[key] = {"stage": "active", "page_id": existing_page_id, "updated_at": _iso_now()}
            _save_state(STATE)
        _schedule_start_reminder(
            page_id=existing_page_id,
            channel=channel,
            thread_ts=thread_ts,
            task_name=pending_task["task_name"],
            micro_action=pending_task["micro_action"],
            run_at=start_dt,
        )
        # 判断(重複プロンプト解消、方針A): スケジュール確定も定型フェーズ。
        # result.pm_response(LLM自由文)は表示せず、固定文のみを表示する。
        scheduled_text = f"▶ {start_dt.strftime('%Y-%m-%d %H:%M')} からの着手を予定として登録しました。"
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=scheduled_text,
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": scheduled_text}}],
        )
        _rerender_card(client, existing_page_id)
        return

    _register_new_task(client, channel, thread_ts, key, user_id, pending_task, start_dt, is_past_start, time_block)


@_serialized_operation
def _register_new_task(
    client,
    channel: str,
    thread_ts: str,
    key: str,
    user_id: str,
    pending_task: Dict[str, Any],
    start_dt: Optional[datetime],
    is_past_start: bool,
    time_block: Optional[str],
) -> None:
    """新規タスクのNotion登録・カード投稿・リマインド登録(Phase 3項目1: `/task`
    モーダル経由の登録と、テキスト経由の`handle_start_time_reply`の両方から呼ぶ
    共通アダプタ。登録経路を2本作らない)。

    start_dtがNoneの場合は稼働開始時刻を伴わない登録(P2は稼働開始が必須では
    ないため)。この場合Scheduled Start/Time Blockは書き込まず、リマインドも
    予約しない。"""
    with state_lock():
        existing = STATE.get(key, {})
        if existing.get("stage") in {"active", "completed"} and existing.get("page_id"):
            return
    payload = {
        "request_id": f"{channel}:{thread_ts}",
        "task_name": pending_task["task_name"],
        "due_date": pending_task["due_date"],
        "priority": pending_task["priority"],
        "estimated_mins": pending_task["estimated_mins"],
        "micro_action": pending_task["micro_action"],
        "pm_feedback": pending_task.get("pm_feedback", ""),
        "slack_user_id": user_id,
        "scheduled_start": start_dt.isoformat() if start_dt else None,
        "time_block": time_block,
    }
    if is_past_start:
        # すでに着手済みとして受理する場合は、Readyで作ってから着手させるのではなく
        # 最初からIn Progressで作成する。
        payload["status"] = STATUS_IN_PROGRESS
    # C-4-a: create_taskがキューに積まれてもリマインドの予定時刻を逃さないよう、
    # page_id=Noneの状態でremindersに先行登録し、pending_writesとreminder_job_idで紐付ける。
    reminder_job_id = f"reminder:pending:{channel}:{thread_ts}"
    try:
        page_id = _durable_write(
            "create_task",
            payload,
            channel,
            thread_ts,
            lambda: notion.create_task(**payload),
            extra={"reminder_job_id": reminder_job_id},
        )
    except NotionTaskError as e:
        _clear_awaiting_on_registration_failure(key, channel, thread_ts, client, e)
        return
    if page_id is _QUEUED:
        # create_taskの時点ではまだpage_idが存在しないためカードは投稿できない。
        # 復旧はflushジョブ(_handle_pending_write_success)がカード投稿・page_id反映まで行う。
        with state_lock():
            if start_dt is not None and not is_past_start:
                STATE.setdefault("reminders", {})[reminder_job_id] = {
                    "kind": "start_reminder",
                    "page_id": None,
                    "channel": channel,
                    "thread_ts": thread_ts,
                    "task_name": pending_task["task_name"],
                    "micro_action": pending_task["micro_action"],
                    "run_at": start_dt.isoformat(),
                }
            STATE[key] = {"stage": "pending_write", "updated_at": _iso_now()}
            _save_state(STATE)
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
        return

    task = TaskExtraction(
        is_ready=True,
        task_name=pending_task["task_name"],
        due_date=pending_task["due_date"],
        priority=pending_task["priority"],
        estimated_mins=pending_task["estimated_mins"],
        micro_action=pending_task["micro_action"],
        pm_response="",
    )
    timer_state = "running" if is_past_start else None
    timer_preview: Dict[str, Any] = {}
    if is_past_start:
        _timer_start(timer_preview, start_dt)
    # 判断(重複プロンプト解消、方針A): 登録確定は定型フェーズ。result.pm_response
    # (LLM自由文)は表示せず、固定文のみを表示する(カード自体がblocksで詳細を示す)。
    if start_dt is None:
        confirmation_text = "✅ タスクを登録しました。着手する準備ができたらカードの「▶ 着手」を押してください。"
    elif is_past_start:
        confirmation_text = f"▶ {start_dt.strftime('%H:%M')}からすでに着手済みとして記録しました。"
    else:
        confirmation_text = f"▶ {start_dt.strftime('%Y-%m-%d %H:%M')} からの着手を予定として登録しました。"
    with state_lock():
        STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
        STATE.setdefault("timers", {})[page_id] = {
            **timer_preview, "owner_user_id": user_id, "channel": channel,
            "thread_ts": thread_ts, "task_name": pending_task["task_name"],
        }
        _save_state(STATE)
    posted = client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=confirmation_text,
        blocks=build_task_card(page_id, task, timer_state=timer_state, timer_entry=timer_preview),
    )
    with state_lock():
        STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
        timer = STATE.setdefault("timers", {}).setdefault(page_id, {})
        timer.update(timer_preview if is_past_start else {"state": None})
        timer.update(
            {
                "owner_user_id": user_id,
                "channel": channel,
                "thread_ts": thread_ts,
                "message_ts": posted["ts"],
                "task_name": pending_task["task_name"],
            }
        )
        _save_state(STATE)

    if start_dt is not None and not is_past_start:
        _schedule_start_reminder(
            page_id=page_id,
            channel=channel,
            thread_ts=thread_ts,
            task_name=pending_task["task_name"],
            micro_action=pending_task["micro_action"],
            run_at=start_dt,
        )


    _finish_durable_write("create_task", payload, channel, thread_ts)


def handle_bottleneck_reply(client, channel: str, thread_ts: str, key: str, text: str) -> None:
    page_id = STATE[key]["page_id"]
    notion.update_bottleneck(page_id, text)
    advice = llm.invoke(
        [
            SystemMessage(content=PM_PERSONA + "\n\n" + _now_context()),
            HumanMessage(
                content=(
                    "部下から次のボトルネック報告がありました。感情を取り除き、"
                    "次に取るべき具体的なアクションを1つ、厳格な口調で短く指示してください。\n\n"
                    f"報告内容: {text}"
                )
            ),
        ]
    )
    feedback_text = f"[ボトルネック] {text} / [PM] {advice.content}"
    _write_or_queue(
        "append_pm_feedback",
        {"page_id": page_id, "text": feedback_text},
        channel,
        thread_ts,
        lambda: notion.append_pm_feedback(page_id, feedback_text),
    )
    _post_llm_text(client, channel, thread_ts, advice.content)
    with state_lock():
        STATE[key]["stage"] = "active"
        STATE[key]["updated_at"] = _iso_now()
        _save_state(STATE)


def handle_postpone_reply(client, channel: str, thread_ts: str, key: str, text: str) -> None:
    page_id = STATE[key]["page_id"]
    system = SystemMessage(content=PM_PERSONA + "\n\n" + _now_context())
    judgement: PostponeJudgement = _invoke_structured(
        PostponeJudgement,
        postpone_judge,
        [
            system,
            HumanMessage(
                content=(
                    "部下から延期申請がありました。新しい締切日(YYYY-MM-DD)と延期理由が"
                    "明確に含まれているか、理由が正当か(外部要因のブロッカー・依存タスクの遅延等)"
                    "を判定してください。「忙しかった」「後回しにした」等の自己都合や怠慢は却下してください。\n\n"
                    f"申請内容: {text}"
                )
            ),
        ],
    )
    if judgement.is_legitimate and judgement.new_due_date:
        # 承認: 締切更新 + ステータスをDeferredに変更(2-2)
        due_date = judgement.new_due_date
        _write_or_queue(
            "update_due_date",
            {"page_id": page_id, "due_date": due_date},
            channel,
            thread_ts,
            lambda: notion.update_due_date(page_id, due_date),
        )
        _write_or_queue(
            "update_status",
            {"page_id": page_id, "status": STATUS_DEFERRED},
            channel,
            thread_ts,
            lambda: notion.update_status(page_id, STATUS_DEFERRED),
        )
        _write_or_queue(
            "clear_schedule",
            {"page_id": page_id},
            channel,
            thread_ts,
            lambda: notion.clear_schedule(page_id),
        )
        feedback_text = f"[延期承認] {text} / [PM] {judgement.pm_response}"
        _write_or_queue(
            "append_pm_feedback",
            {"page_id": page_id, "text": feedback_text},
            channel,
            thread_ts,
            lambda: notion.append_pm_feedback(page_id, feedback_text),
        )

        # C-3: 延期承認された瞬間に「今日の予定時刻」に対するリマインド/追跡ジョブが残っていると、
        # 承認された本人が誤って追及される。稼働開始時刻は改めて宣言させる。
        cancel_task_jobs(page_id)
        try:
            task_data = notion.get_task(page_id)
            task_name = task_data.get("task_name") or "(無題タスク)"
            priority = task_data.get("priority") or ""
            micro_action = task_data.get("micro_action") or ""
            try:
                estimated_mins = int(task_data.get("estimated_mins") or 0)
            except (TypeError, ValueError):
                estimated_mins = 0
        except NotionTaskError:
            logger.exception("延期承認後のタスク再取得に失敗しました (page_id=%s)", page_id)
            task_name = priority = micro_action = ""
            estimated_mins = 0

        with state_lock():
            STATE[key] = {
                "stage": "awaiting_start_time",
                "existing_page_id": page_id,
                "pending_task": {
                    "task_name": task_name,
                    "due_date": due_date,
                    "priority": priority,
                    "estimated_mins": estimated_mins,
                    "micro_action": micro_action,
                    "pm_feedback": "",
                },
                "updated_at": _iso_now(),
                "expires_at": _awaiting_expires_at(),
            }
            _save_state(STATE)

        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                f"延期を承認しました。新しい締切は {due_date} です。\n"
                "いつ着手するか、改めて宣言してください。締切だけ動かして着手予定を決めないのは、"
                "単なる先送りです。"
            ),
        )
    elif judgement.is_legitimate:
        # 2-1: 理由は正当だが新締切日が欠落 → [延期保留]として記録し、日付のみ再提出を求める
        feedback_text = f"[延期保留] {text} / [PM] {judgement.pm_response}"
        _write_or_queue(
            "append_pm_feedback",
            {"page_id": page_id, "text": feedback_text},
            channel,
            thread_ts,
            lambda: notion.append_pm_feedback(page_id, feedback_text),
        )
        _post_llm_text(client, channel, thread_ts, judgement.pm_response)
        # stage stays "awaiting_postpone" — 日付のみ再提出を求める
    else:
        feedback_text = f"[延期却下] {text} / [PM] {judgement.pm_response}"
        _write_or_queue(
            "append_pm_feedback",
            {"page_id": page_id, "text": feedback_text},
            channel,
            thread_ts,
            lambda: notion.append_pm_feedback(page_id, feedback_text),
        )
        _post_llm_text(client, channel, thread_ts, judgement.pm_response)
        # stage stays "awaiting_postpone" — demand a legitimate resubmission


# ---------------------------------------------------------------------------
# Intent dispatch (Phase 1-A)
# ---------------------------------------------------------------------------

_AWAITING_STAGES = {"awaiting_start_time", "awaiting_bottleneck", "awaiting_postpone", "awaiting_approval"}


def _page_id_for_intent_shortcut(state: Optional[Dict[str, Any]]) -> Optional[str]:
    """完了/実績報告のテキスト意図を、現在の会話ステージに関係なく処理してよい
    Notionページが既にあるかどうかを判定する。"""
    if not state:
        return None
    return state.get("page_id") or state.get("existing_page_id")


# ---------------------------------------------------------------------------
# Phase 2: 未実装のテキスト意図(PAUSE/POSTPONE/CONSULT/STATUS)への案内
# ---------------------------------------------------------------------------
# 1-Aでは意図としては分類するがアクションとしては実行しない(スコープを絞った判断、
# Phase 0/1で確認済み)。ただし"active"ステージでは2通目以降テキストに一切応答しない
# (👀のみ)ため、ユーザーには「無反応」に見えていた。状態機械・意図の優先順位・
# Notion書き込みロジックには一切手を入れず、表示するテキストを
# `_button_label_hint`(1-Cで導入済み、実際に描画中のボタンから動的に生成)経由で
# 具体化するだけの、表示層の変更に留める。

_INTENT_ACTION_MAP = {
    INTENT_PAUSE: "pause_task",
    INTENT_POSTPONE: "postpone_task",
    INTENT_CONSULT: "consult_task",
}

_INTENT_UNAVAILABLE_HINTS = {
    INTENT_PAUSE: "ℹ️ 現在は休憩を記録できる状態ではありません(未着手または既に休憩中です)。",
    INTENT_POSTPONE: "ℹ️ 現在は延期を申請できる状態ではありません。",
    INTENT_CONSULT: "ℹ️ 現在は相談を報告できる状態ではありません。",
}


def _status_summary_text(page_id: str) -> str:
    """STATUS意図への応答用に、現在の状態を1行で要約する。カード描画と同じ
    `_current_effective_state`を経由するため、カードと矛盾した状態を案内しない。"""
    task, timer_state, timer_entry, notion_status = _current_effective_state(page_id)
    if task is None:
        return "ℹ️ 現在の状態を取得できませんでした。しばらくしてから再度お試しください。"
    now = datetime.now(ZoneInfo(TIMEZONE))
    line = _timer_status_line(timer_state, timer_entry, now)
    return line or f"*状態:* {notion_status or '不明'}"


def _guidance_for_unhandled_intent(intent: str, page_id: str) -> str:
    """PAUSE/POSTPONE/CONSULT/STATUSのテキスト意図に対する案内文を返す。
    実際に押せるボタンが分かる場合はそのラベルを名指しする(描画されていない
    ボタンを案内しない、1-Cと同じ原則)。"""
    if intent == INTENT_STATUS:
        return _status_summary_text(page_id)
    action_id = _INTENT_ACTION_MAP.get(intent)
    with state_lock():
        timer_entry = STATE.get("timers", {}).get(page_id)
    timer_state = timer_entry.get("state") if timer_entry else None
    label = _button_label_hint(timer_state, action_id) if action_id else ""
    if label:
        return f"ℹ️ テキストでの操作は受け付けていません。カードの「{label}」ボタンを押してください。"
    return _INTENT_UNAVAILABLE_HINTS.get(intent, "ℹ️ このタスクはカード上のボタンで操作してください。")


_ESCAPE_HINT_TEXT = (
    "同じ内容の確認が続いています。この入力待ちを取り消すには「取消」または「キャンセル」と"
    "返信してください。"
)


def _post_warning_or_escape(client, channel: str, thread_ts: str, key: str, warning_text: str) -> None:
    """1-A項目5: 同一スレッドで同じ警告文を2回連続で返そうとした場合、3回目を待たず
    定型文の代わりに脱出手順(取消/キャンセル)を提示する。無限ループでユーザーが
    詰む(R-01/R-02/R-03の背景にあった症状)のを防ぐ最終防波堤。"""
    with state_lock():
        state = STATE.get(key) or {}
        last_warning = state.get("last_warning_text")
        repeat_count = state.get("warning_repeat_count", 0)
        if last_warning == warning_text:
            repeat_count += 1
        else:
            repeat_count = 0
        if key in STATE:
            STATE[key]["last_warning_text"] = warning_text
            STATE[key]["warning_repeat_count"] = repeat_count
            _save_state(STATE)

    if repeat_count >= 1:
        _post_llm_text(client, channel, thread_ts, f"{warning_text}\n\n{_ESCAPE_HINT_TEXT}")
    else:
        _post_llm_text(client, channel, thread_ts, warning_text)


def _cancel_awaiting_input(client, channel: str, thread_ts: str, key: str, *, reason_text: str) -> None:
    """1-A項目3: 取消/キャンセル/やめる、またはタイムアウトでawaiting_*から脱出する。
    Notionページが既に存在する場合はそれを失わず"active"へ戻し、まだ存在しない
    (登録前)場合のみ会話状態そのものを破棄する。"""
    with state_lock():
        state = STATE.get(key) or {}
        page_id = state.get("existing_page_id") or state.get("page_id")
        if page_id:
            STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now()}
        else:
            STATE.pop(key, None)
        _save_state(STATE)
    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=reason_text)


def _record_actual_only(client, channel: str, thread_ts: str, key: str, page_id: str, actual_mins: int) -> None:
    """判断1: 完了意図を伴わない単独の実績報告(『実作業時間◯分』)を記録する。
    record_completionをそのまま流用する(完了経路を新たに増やさない)。タイマーの
    実測データが無いため、end_time=現在時刻、start_time=そこから申告分数を遡った
    時刻として合成する。休憩時間は把握できないため、判断2に基づきbreak_minsは
    0(=休憩しなかった、という誤った断定)ではなくNone(未入力)として記録する。
    Statusには触れない(完了はしていない)。Actual Sourceは"self_report"として記録する
    (判断2)。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    end_time = now.isoformat()
    start_time = (now - timedelta(minutes=actual_mins)).isoformat()
    try:
        result = _write_or_queue(
            "record_completion",
            {"page_id": page_id, "start_time": start_time, "end_time": end_time,
             "actual_mins": actual_mins, "break_mins": None, "actual_source": ACTUAL_SOURCE_SELF_REPORT},
            channel,
            thread_ts,
            lambda: notion.record_completion(
                page_id, start_time, end_time, actual_mins, None, actual_source=ACTUAL_SOURCE_SELF_REPORT
            ),
        )
    except NotionTaskError as e:
        _report_notion_error(client, channel, thread_ts, key, e)
        return
    if result is _QUEUED:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
    else:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                f"📝 実作業時間 {actual_mins}分 を記録しました。これで完了ですか？\n"
                "完了なら「完了」と返信するか、カードの✅完了ボタンを押してください。"
            ),
        )
    with state_lock():
        STATE[key] = {"stage": "active", "page_id": page_id, "updated_at": _iso_now(), "last_intent": INTENT_REPORT_ACTUAL}
        _save_state(STATE)


# ---------------------------------------------------------------------------
# Slack events
# ---------------------------------------------------------------------------

def on_message(event, client):
    event_id = event.get("client_msg_id") or f"{event.get('channel')}:{event.get('ts')}"
    if _is_duplicate_event(event_id):
        logger.info("重複イベントを検出したためスキップします: %s", event_id)
        return

    if event.get("subtype") is not None or event.get("bot_id"):
        return
    if event.get("channel") != CHANNEL_INBOX_ID:
        return
    text = (event.get("text") or "").strip()
    if not text:
        return

    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    user_id = event["user"]
    key = _key(channel, thread_ts)
    with state_lock():
        state = STATE.get(key)

    # 1-A項目3: awaiting_*のタイムアウト失効チェック(意図分類より先に行う)。
    stage = state.get("stage") if state else None
    if state and stage in _AWAITING_STAGES and _is_awaiting_expired(state.get("expires_at"), datetime.now(ZoneInfo(TIMEZONE))):
        _cancel_awaiting_input(
            client, channel, thread_ts, key,
            reason_text="⏰ 入力待ちがタイムアウトしたため解除しました。もう一度最初からお願いします。",
        )
        return

    intent = classify_intent(text)

    try:
        # 1-A項目1/5: OTHER以外の意図は、現在の会話ステージに関係なく先に処理する。
        if intent == INTENT_CANCEL_INPUT and stage in _AWAITING_STAGES:
            _cancel_awaiting_input(client, channel, thread_ts, key, reason_text="🚫 入力を取り消しました。")
            return

        shortcut_page_id = _page_id_for_intent_shortcut(state)
        if shortcut_page_id and _task_write_pending(shortcut_page_id):
            client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
            return
        if intent == INTENT_COMPLETE and shortcut_page_id and stage != "completed":
            _complete_task_flow(client, channel, thread_ts, key, shortcut_page_id)
            return

        if intent == INTENT_REPORT_ACTUAL and shortcut_page_id and stage != "completed":
            actual_mins = _extract_minutes(text)
            if actual_mins is not None:
                if state.get("last_intent") == INTENT_COMPLETE:
                    # 判断1: 直前に完了意図があったスレッドでの実績報告は、完了として
                    # 確定させる(実績値をそのまま完了処理に渡す)。
                    _complete_task_flow(
                        client, channel, thread_ts, key, shortcut_page_id, actual_mins_override=actual_mins
                    )
                else:
                    _record_actual_only(client, channel, thread_ts, key, shortcut_page_id, actual_mins)
                return
            # 分数を抽出できない場合は通常のフローにフォールバックする(下へ)。

        if state:
            with state_lock():
                if key in STATE:
                    STATE[key]["last_intent"] = intent
                    _save_state(STATE)

        if state and state.get("stage") == "awaiting_bottleneck":
            handle_bottleneck_reply(client, channel, thread_ts, key, text)
        elif state and state.get("stage") == "awaiting_postpone":
            handle_postpone_reply(client, channel, thread_ts, key, text)
        elif state and state.get("stage") == "awaiting_start_time":
            handle_start_time_reply(client, channel, thread_ts, key, text, user_id)
        elif state and state.get("stage") == "pending_write":
            # Notion登録の復旧待ち。再投稿は不要なので👀だけ付けて無視する。
            _react_eyes(client, channel, event["ts"])
            return
        elif state and state.get("stage") == "completed":
            # R-3: 完了済みスレッドへの再投稿でhandle_task_collection()に落ちて
            # 二重登録されるのを防ぐ。activeと同様に👀のみ返す(一度だけ短文で案内)。
            _react_eyes(client, channel, event["ts"])
            if not state.get("hinted"):
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                    text="このタスクは完了済みです。新しいタスクは #inbox に新規投稿してください。",
                )
                with state_lock():
                    STATE[key]["hinted"] = True
                    _save_state(STATE)
            return
        elif state and state.get("stage") == "active":
            _react_eyes(client, channel, event["ts"])
            if intent in (INTENT_PAUSE, INTENT_POSTPONE, INTENT_CONSULT, INTENT_STATUS) and state.get("page_id"):
                # Phase 2: 未実装のテキスト意図でも無反応にしない(表示のみ、状態は変更しない)。
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                    text=_guidance_for_unhandled_intent(intent, state["page_id"]),
                )
                return
            if not state.get("hinted"):
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                    text="ℹ️ このタスクはカード上のボタンで操作してください。テキストでの追加指示は受け付けません。",
                )
                with state_lock():
                    STATE[key]["hinted"] = True
                    _save_state(STATE)
            return  # card already posted; ignore side chatter in this thread
        else:
            handle_task_collection(client, channel, thread_ts, key, user_id)
    except NotionTaskError as e:
        _report_notion_error(client, channel, thread_ts, key, e)
    except (
        anthropic.NotFoundError,
        anthropic.BadRequestError,
        anthropic.AuthenticationError,
        anthropic.PermissionDeniedError,
    ) as e:
        logger.exception(
            "Claude API設定エラー: リトライでは解決しない恒久的なエラーです"
        )
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ Claude APIの設定エラーが発生しました。\n"
                f"原因: {type(e).__name__}\n"
                "これはモデル名やAPIキーなど設定ミスによる恒久的なエラーです。"
                "再投稿しても解決しません。管理者にANTHROPIC_MODEL / ANTHROPIC_API_KEYの"
                "設定確認を依頼してください。"
            ),
        )
    except (
        anthropic.RateLimitError,
        anthropic.APIConnectionError,
        anthropic.InternalServerError,
    ) as e:
        logger.exception(
            "Claude API一時エラー: リトライで解決する可能性があります"
        )
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ Claude API側で一時的な問題が発生しました。\n"
                f"詳細: {type(e).__name__}\n"
                "しばらく待ってから、もう一度投稿し直してください。"
            ),
        )
    except anthropic.APIError as e:
        logger.exception("Claude APIエラー: タスク解析中にAnthropic APIでエラーが発生しました")
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ Claude APIエラーが発生しました。\n"
                f"詳細: {type(e).__name__}\n"
                "しばらく待ってから、もう一度投稿し直してください。解消しない場合は管理者に連絡してください。"
            ),
        )
    except ValueError as e:
        logger.exception("LLM出力からのJSON抽出に失敗しました")
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ 応答内容の解析に失敗しました。\n"
                "お手数ですが、タスク内容(タスク名・締切・優先度・5分着手アクション・見積もり時間)を"
                "もう一度、簡潔に投稿し直してください。"
            ),
        )
    except Exception as e:
        logger.exception("failed to handle message")
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=(
                "⚠️ 内部エラーが発生しました。\n"
                f"詳細: {type(e).__name__}: {e}\n"
                "もう一度投稿し直してください。解消しない場合は管理者に連絡してください。"
            ),
        )


def _button_context(body):
    page_id = body["actions"][0]["value"]
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id, {})
        if timer.get("channel") and timer.get("thread_ts"):
            return page_id, timer["channel"], timer["thread_ts"]
    channel = body["channel"]["id"]
    message = body["message"]
    thread_ts = message.get("thread_ts") or message["ts"]
    return page_id, channel, thread_ts


# _validate_transition と許可遷移テーブル(ACTION_ALLOWED_CURRENT_STATUS /
# ACTION_ALLOWED_TIMER_STATES)は pure.py からimport済み(R-1)。


def _slack_thread_link(channel: Optional[str], thread_ts: Optional[str]) -> Optional[str]:
    """進行中タスクのスレッドへ飛べるSlackリンクを組み立てる(取得できなければNone)。"""
    if not channel or not thread_ts:
        return None
    return f"https://slack.com/archives/{channel}/p{str(thread_ts).replace('.', '')}"


def _wip_conflict_message(conflict: Dict[str, Any]) -> str:
    """F-2: WIP制限でブロックしたときの案内文。
    以前は「完了させるか、休憩に切り替えて」とだけ書いており、(1)進行中カードが
    どこにあるか分からない (2)カードに実際に描画されているボタン名と一致しない、
    という二重の行き止まりになっていた。実際のボタン名とスレッドリンクを出す。"""
    state = conflict.get("state")
    complete_label = _button_label_hint(state, "complete_task") or "完了"
    pause_label = _button_label_hint(state, "pause_task")
    elapsed = _format_elapsed_minutes(conflict.get("elapsed_mins") or 0)
    actions = f"「{complete_label}」"
    if pause_label:
        actions += f"または「{pause_label}」"
    link = _slack_thread_link(conflict.get("channel"), conflict.get("thread_ts"))
    where = f" 進行中のカードはこちら: {link}" if link else ""
    return (
        f"「{conflict['task_name']}」が進行中です(経過 {elapsed})。"
        f"同時に着手できるのは1件のみです。進行中のカードで{actions}を押してから、"
        f"もう一度この着手ボタンを押してください。{where}"
        f"(なお{_LONG_RUNNING_THRESHOLD_HOURS}時間以上放置されたタスクは自動で中断され、ロックは解除されます)"
    )


def _guard_button(client, body, page_id: str, channel: str, thread_ts: str, action: str) -> Optional[str]:
    """本人確認・状態遷移・WIP制限(3-2-A)を検証する。拒否した場合はephemeralメッセージを送りNoneを返す。
    許可された場合は現在のNotionステータスを返す(呼び出し元がBlockedからの復帰等を検知できるように)。
    R-6: 所有者判定はNotionの `Slack User` を正とする。timersのowner_user_idは高速パスの
    キャッシュとしてのみ使う(Notion側に値が無ければキャッシュにフォールバック)。"""
    user_id = body["user"]["id"]

    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
    timer_state = timer.get("state") if timer else None

    try:
        task_data = notion.get_task(page_id)
        current_status = task_data["status"]
    except NotionTaskError as e:
        logger.exception("ステータス確認のためのNotion取得に失敗しました (page_id=%r)", page_id)
        client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=f"⚠️ Notion連携エラーが発生しました。詳細: {e}"
        )
        return None

    owner = task_data.get("slack_user") or (timer.get("owner_user_id") if timer else None)
    if not owner:
        logger.warning(
            "page_id=%r の所有者情報が見つからないため、本人確認をスキップします"
            "(Slack Userプロパティ追加前に作成されたタスク等)。",
            page_id,
        )
    elif owner != user_id:
        client.chat_postEphemeral(
            channel=channel,
            user=user_id,
            thread_ts=thread_ts,
            text="⚠️ このタスクの操作は登録者本人のみ可能です。",
        )
        return None

    if _task_write_pending(page_id):
        client.chat_postEphemeral(channel=channel, user=user_id, thread_ts=thread_ts,
                                  text="このタスクは保存・表示の復旧待ちです。自動再試行が完了してから操作してください。")
        return None

    reason = _validate_transition(action, current_status, timer_state)
    if reason:
        client.chat_postEphemeral(channel=channel, user=user_id, thread_ts=thread_ts, text=reason)
        return None

    if action == "start_task":
        conflict = _find_wip_conflict(page_id, datetime.now(ZoneInfo(TIMEZONE)))
        if conflict:
            client.chat_postEphemeral(
                channel=channel,
                user=user_id,
                thread_ts=thread_ts,
                text=_wip_conflict_message(conflict),
            )
            return None

    return current_status


def _safe_button_handler(func):
    """1-B: 全ボタンハンドラに適用する安全網。`ack()`は各ハンドラの先頭で個別に
    呼ぶ(3秒以内厳守のため、このデコレータはそこには関与しない)。ack()後に
    送出された未捕捉の例外を捕まえ、必ず可視のエラーメッセージをユーザーに返す
    (R-04: サイレントno-op防止。個々のハンドラ内で既にNotionTaskError等を握って
    可視応答済みの経路はそこでreturnしているため、ここまで例外は伝播しない —
    このデコレータは「想定外の」例外に対する最後の防波堤)。"""

    @functools.wraps(func)
    def wrapper(ack, body, client):
        try:
            return func(ack, body, client)
        except Exception:
            logger.exception("ボタンハンドラ %s で未捕捉の例外が発生しました", func.__name__)
            try:
                channel = body["channel"]["id"]
                user_id = body["user"]["id"]
                message = body.get("message", {})
                thread_ts = message.get("thread_ts") or message.get("ts")
                client.chat_postEphemeral(
                    channel=channel,
                    user=user_id,
                    thread_ts=thread_ts,
                    text="⚠️ 処理中に内部エラーが発生しました。もう一度お試しください。解消しない場合は管理者に連絡してください。",
                )
            except Exception:
                logger.exception("ボタンハンドラの例外通知自体にも失敗しました")
            return None

    return wrapper

def _safe_view_handler(func):
    """G-15: view submission(モーダル送信)用の安全網。

    ボタン用の`_safe_button_handler`はbodyの形が違うため流用できない
    (view submissionのbodyには`channel`も`message`も無い)。ack済みで
    モーダルが閉じた後に例外が出ると、タスクは処理されずエラーも表示されない
    (モーダルは正常に閉じるのでユーザーは成功したと誤認する)。
    ここで捕まえてephemeralで通知する。"""

    @functools.wraps(func)
    def wrapper(ack, body, client):
        try:
            return func(ack, body, client)
        except Exception:
            logger.exception("view submissionハンドラ %s で未捕捉の例外が発生しました", func.__name__)
            try:
                user_id = (body.get("user") or {}).get("id")
                metadata = {}
                try:
                    metadata = json.loads((body.get("view") or {}).get("private_metadata") or "{}")
                except (TypeError, ValueError):
                    pass
                channel = metadata.get("channel") or CHANNEL_INBOX_ID
                if user_id and channel:
                    client.chat_postEphemeral(
                        channel=channel,
                        user=user_id,
                        text=(
                            "⚠️ 処理中に内部エラーが発生しました。反映されていない可能性があります。"
                            "もう一度お試しください。解消しない場合は管理者に連絡してください。"
                        ),
                    )
            except Exception:
                logger.exception("view submissionの例外通知自体にも失敗しました")
            return None

    return wrapper


@_safe_button_handler
def on_start(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    current_status = _guard_button(client, body, page_id, channel, thread_ts, "start_task")
    if current_status is None:
        return
    key = _key(channel, thread_ts)
    now = datetime.now(ZoneInfo(TIMEZONE))

    # G-11: WIP枠の最終判定と確保を不可分に行う。`_guard_button`内の
    # `_find_wip_conflict`は(Notion確認や期限切れタイマーの回収を伴う)事前チェックで、
    # そこからここまでの間にロックが途切れるため、同時押下で2件通っていた。
    claimed, previous_timer, conflict = _claim_wip_slot(page_id, now)
    if not claimed:
        client.chat_postEphemeral(
            channel=channel,
            user=body["user"]["id"],
            thread_ts=thread_ts,
            text=(
                f"「{conflict['task_name']}」が進行中です(経過 {conflict['elapsed_mins']}分)。"
                "着手できるのは1件のみ。完了させるか、休憩に切り替えてから再度押してください。"
            ),
        )
        return

    try:
        result = _write_or_queue(
            "update_status",
            {"page_id": page_id, "status": STATUS_IN_PROGRESS},
            channel,
            thread_ts,
            lambda: notion.update_status(page_id, STATUS_IN_PROGRESS),
        )
    except NotionTaskError as e:
        _release_wip_claim(page_id, previous_timer)
        _report_notion_error(client, channel, thread_ts, key, e)
        return
    if result is _QUEUED:
        _release_wip_claim(page_id, previous_timer)
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
        return

    cancel_task_jobs(page_id)

    if current_status == STATUS_BLOCKED:
        # C-1: Blockedからの復帰は無言で通さず、遅延理由の報告を求める。
        text = (
            "▶ 着手を記録しました。ただしこのタスクは期限超過により`Blocked`になっていたものです。"
            "遅延の理由をこのスレッドに報告してください。"
        )
    else:
        text = "⏱️ タイマー開始。5分以内に着手アクションを実行してください。言い訳は受け付けません。"
    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    _rerender_card(client, page_id)


@_safe_button_handler
def on_pause(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "pause_task") is None:
        return
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        if timer:
            _timer_pause(timer, now)
            _save_state(STATE)
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text="☕ 休憩を記録しました。10分以内に再開すること。だらだらと延ばさないように。",
    )
    _rerender_card(client, page_id)


@_safe_button_handler
def on_resume(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "resume_task") is None:
        return
    now = datetime.now(ZoneInfo(TIMEZONE))
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        if timer:
            _timer_resume(timer, now)
            _save_state(STATE)
    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text="▶️ 再開しました。集中すること。")
    _rerender_card(client, page_id)


@_serialized_operation
def _complete_task_flow(
    client,
    channel: str,
    thread_ts: str,
    key: str,
    page_id: str,
    *,
    actual_mins_override: Optional[int] = None,
    break_mins_override: Optional[int] = None,
) -> None:
    """完了処理の共通アダプタ(1-A/1-B/R-04)。ボタン押下(on_complete)とテキストでの
    完了意図(on_messageのCOMPLETE意図)の両方がここを呼ぶ。完了経路を2本に分けない。

    判断2: Notion側の書き込みは1回のpages.update(notion.complete_task)にまとめる
    (Status=Done / Start-End Time / Actual-Break Mins を同時に書く)。これにより
    「Statusだけ更新できて実績は書けなかった」という半端な状態が構造的に発生しなくなる。
    ローカルのタイマーをdone化する・会話ステージをcompletedに遷移させるのは、この
    書き込みが確定成功した*後*にのみ行う(判断2-③)。書き込みが失敗/キュー投入された
    場合はローカル状態を一切変更しないため、失敗時はもう一度「完了」を実行するだけで
    安全に再試行できる(ロールバック処理は不要)。

    actual_mins_overrideは、タイマー実測データが無い状態でユーザーがテキストで
    実作業時間を申告した場合(判断1: 「実作業時間◯分」の直前に完了意図があった
    スレッド)に、その申告値をNotionへ書き込むために使う。"""
    now = datetime.now(ZoneInfo(TIMEZONE))
    actual_source: Optional[str] = None
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        measured = bool(timer and (timer.get("segments") or timer.get("current_start")))
        if measured:
            # 実データは書き込み成功後にしか確定させない(判断2-③)ため、コピー上で
            # 完了させて値だけを覗き見る(pure._timer_completeをそのまま再利用し、
            # ロジックの二重実装を避ける)。
            preview = dict(timer)
            preview["segments"] = list(timer.get("segments", []))
            _timer_complete(preview, now)
            actual_mins = _timer_actual_mins(preview)
            break_mins = _timer_break_mins(preview)
            start_time = preview["segments"][0]["start"]
            end_time = now.isoformat()
            actual_source = ACTUAL_SOURCE_TIMER
        elif actual_mins_override is not None:
            measured = True
            actual_mins = actual_mins_override
            # 判断2: 実測が無い場合、0(=休憩しなかった)と断定しない。完了報告モーダルで
            # 明示的に入力された場合のみその値を使い、未入力ならNone(不明)のままにする。
            break_mins = break_mins_override
            end_time = now.isoformat()
            start_time = (now - timedelta(minutes=actual_mins_override)).isoformat()
            # 判断2確認事項3: タイマーが動いていても、ユーザーが分数を上書き申告した
            # 時点でその数値は自己申告であり実測ではない。
            actual_source = ACTUAL_SOURCE_SELF_REPORT
        else:
            actual_mins = break_mins = None
            start_time = end_time = None

    if measured:
        op, payload, execute = (
            "complete_task",
            {
                "page_id": page_id,
                "start_time": start_time,
                "end_time": end_time,
                "actual_mins": actual_mins,
                "break_mins": break_mins,
                "actual_source": actual_source,
            },
            lambda: notion.complete_task(
                page_id,
                start_time=start_time,
                end_time=end_time,
                actual_mins=actual_mins,
                break_mins=break_mins,
                actual_source=actual_source,
            ),
        )
    else:
        op, payload, execute = (
            "update_status",
            {"page_id": page_id, "status": STATUS_DONE},
            lambda: notion.update_status(page_id, STATUS_DONE),
        )

    payload["completed_at"] = now.isoformat()
    try:
        result = _durable_write(op, payload, channel, thread_ts, execute)
    except NotionTaskError as e:
        _report_notion_error(client, channel, thread_ts, key, e)
        return
    if result is _QUEUED:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=_PENDING_WRITE_MESSAGE)
        return

    _finalize_local_write(op, payload, channel, thread_ts)

    # ここまで来たら書き込みは確定成功。ここで初めてローカル状態を反映する。
    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        if timer:
            _timer_complete(timer, now)
        _save_state(STATE)

    if measured:
        try:
            task = _task_snapshot_from_notion(page_id)
            estimated = int(task.estimated_mins or 0)
        except (NotionTaskError, TypeError, ValueError):
            estimated = 0
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=_format_accuracy_report(estimated, actual_mins, break_mins, ACCURACY_TOLERANCE),
        )
    else:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text="✅ 完了を記録しました。\n⚠️ 計測データが見つからないため実績時間は記録されません。",
        )

    _rerender_card(client, page_id)
    cancel_task_jobs(page_id)
    with state_lock():
        # R-3: STATE.pop(key)だと直後の投稿がhandle_task_collection()に落ちて
        # スレッド全体が再解析され、同じタスクが二重登録される。tombstoneに置き換える。
        STATE[key] = {"stage": "completed", "page_id": page_id, "updated_at": _iso_now()}
        _save_state(STATE)


    _finish_durable_write(op, payload, channel, thread_ts)


@_safe_button_handler
def on_complete(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "complete_task") is None:
        return
    key = _key(channel, thread_ts)

    with state_lock():
        timer = STATE.get("timers", {}).get(page_id)
        measured = bool(timer and (timer.get("segments") or timer.get("current_start")))
        task_name = (timer or {}).get("task_name", "")

    if measured:
        # タイマー計測データがあるならそれが最も正確。往復を増やさず即完了する。
        _complete_task_flow(client, channel, thread_ts, key, page_id)
        return

    # Phase 3項目4: 計測データが無い場合は「記録されません」で終わらせず、
    # モーダルで実績を回収する。
    try:
        client.views_open(
            trigger_id=body["trigger_id"],
            view=build_completion_modal(page_id, channel, thread_ts, task_name),
        )
    except Exception:
        logger.exception("完了報告モーダルのオープンに失敗しました (page_id=%s)", page_id)
        # フォールバック: モーダルが開けなくても完了そのものは記録できるようにする。
        _complete_task_flow(client, channel, thread_ts, key, page_id)


@_safe_view_handler
def on_complete_modal_submit(ack, body, client):
    """完了報告モーダルの送信。実績は自己申告のため Actual Source は self_report
    として記録される(`_complete_task_flow`のactual_mins_override経路)。"""
    fields = parse_completion_modal_values(body["view"]["state"]["values"])
    errors = validate_completion_modal_fields(fields)
    if errors:
        _modal_error_ack(ack, errors)
        return
    ack()

    try:
        metadata = json.loads(body["view"].get("private_metadata") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    page_id = metadata.get("page_id")
    channel = metadata.get("channel") or CHANNEL_INBOX_ID
    thread_ts = metadata.get("thread_ts")
    if not page_id or not thread_ts:
        logger.error("完了報告モーダルのprivate_metadataが不正です: %r", metadata)
        client.chat_postEphemeral(
            channel=channel, user=body["user"]["id"],
            text="⚠️ 完了の記録に失敗しました。カードの「✅ 完了」からもう一度お試しください。",
        )
        return

    raw_break = fields.get("break_mins")
    _complete_task_flow(
        client, channel, thread_ts, _key(channel, thread_ts), page_id,
        actual_mins_override=int(str(fields["actual_mins"]).strip()),
        break_mins_override=int(str(raw_break).strip()) if raw_break is not None else None,
    )


@_safe_button_handler
def on_consult(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "consult_task") is None:
        return
    key = _key(channel, thread_ts)
    with state_lock():
        STATE[key] = {
            "stage": "awaiting_bottleneck",
            "page_id": page_id,
            # G-9: updated_atが無いとGCの基準時刻が取れず永久に残っていた。
            "updated_at": _iso_now(),
            "expires_at": _awaiting_expires_at(),
        }
        _save_state(STATE)
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=(
            "⚠️ ボトルネックを具体的に報告してください。"
            "何が・なぜ止まっているのか、感情ではなく事実で述べること。"
        ),
    )


@_safe_button_handler
def on_postpone(ack, body, client):
    ack()
    page_id, channel, thread_ts = _button_context(body)
    if _guard_button(client, body, page_id, channel, thread_ts, "postpone_task") is None:
        return
    key = _key(channel, thread_ts)
    with state_lock():
        STATE[key] = {
            "stage": "awaiting_postpone",
            "page_id": page_id,
            # G-9: updated_atが無いとGCの基準時刻が取れず永久に残っていた。
            "updated_at": _iso_now(),
            "expires_at": _awaiting_expires_at(),
        }
        _save_state(STATE)
    client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=(
            "⏳ 延期には正当な理由と新しい締切日(YYYY-MM-DD)が必要です。"
            "自己都合や怠慢による延期は却下します。理由と新締切を一度に提出してください。"
        ),
    )


# ---------------------------------------------------------------------------
# Phase 3項目2: 推定内容の承認 / 修正
# ---------------------------------------------------------------------------

def _approval_context(body) -> "tuple[str, str, str]":
    channel = body["channel"]["id"]
    message = body["message"]
    thread_ts = message.get("thread_ts") or message["ts"]
    return channel, thread_ts, _key(channel, thread_ts)


@_safe_button_handler
def on_approve_task(ack, body, client):
    """承認ボタン(この内容で登録)。ボタン1回で登録まで完了する。"""
    ack()
    channel, thread_ts, key = _approval_context(body)
    user_id = body["user"]["id"]
    with state_lock():
        state = STATE.get(key) or {}
        pending_task = state.get("pending_task")
        stage = state.get("stage")
    if stage != "awaiting_approval" or not pending_task:
        client.chat_postEphemeral(
            channel=channel, user=user_id, thread_ts=thread_ts,
            text="⚠️ この承認は既に処理済みか、有効期限が切れています。",
        )
        return
    _proceed_after_task_confirmed(client, channel, thread_ts, key, user_id, pending_task)


@_safe_button_handler
def on_modify_task(ack, body, client):
    """修正ボタン。確定済み+推定済みの値を初期値としてモーダルを開く
    (ユーザーが最初から入力し直さなくて済むようにする)。"""
    ack()
    channel, thread_ts, key = _approval_context(body)
    user_id = body["user"]["id"]
    with state_lock():
        state = STATE.get(key) or {}
        pending_task = state.get("pending_task") or {}
    client.views_open(
        trigger_id=body["trigger_id"],
        view=build_task_modal(
            prefill=_pending_task_to_modal_prefill(pending_task),
            private_metadata=json.dumps({"origin": "modify", "channel": channel, "thread_ts": thread_ts}),
        ),
    )


@_safe_button_handler
def on_open_task_modal(ack, body, client):
    """F-5: 差し戻しメッセージに添えた「フォームで入力して登録」ボタン。
    そのスレッドで判明済みの値を初期値にしてタスク登録モーダルを開く。
    自由文の往復が続いても、ここから必ず1送信で登録まで到達できる。"""
    ack()
    channel, thread_ts, key = _approval_context(body)
    with state_lock():
        state = STATE.get(key) or {}
        partial_task = state.get("partial_task") or state.get("pending_task") or {}
    client.views_open(
        trigger_id=body["trigger_id"],
        view=build_task_modal(
            prefill=_pending_task_to_modal_prefill(partial_task),
            private_metadata=json.dumps({"origin": "modify", "channel": channel, "thread_ts": thread_ts}),
        ),
    )


# ---------------------------------------------------------------------------
# Phase 3項目1: `/task` スラッシュコマンド + モーダル
# ---------------------------------------------------------------------------

def on_task_command(ack, body, client):
    """`/task` を受けてモーダルを開く。スラッシュコマンドの引数はタスク名の初期値
    として使う(`/task 講師リストを作る` のような使い方を許容する)。"""
    ack()
    prefill: Dict[str, Any] = {}
    text = (body.get("text") or "").strip()
    if text:
        prefill["task_name"] = text
    try:
        client.views_open(
            trigger_id=body["trigger_id"],
            view=build_task_modal(prefill=prefill, private_metadata=json.dumps({"origin": "slash_command"})),
        )
    except Exception:
        logger.exception("`/task` モーダルのオープンに失敗しました")
        user_id = body.get("user_id")
        if user_id:
            client.chat_postEphemeral(
                channel=body.get("channel_id") or CHANNEL_INBOX_ID,
                user=user_id,
                text="⚠️ タスク登録フォームを開けませんでした。もう一度お試しください。",
            )


def _modal_error_ack(ack, errors: Dict[str, str]) -> None:
    ack(response_action="errors", errors=errors)




@_safe_view_handler
def on_task_modal_submit(ack, body, client):
    """モーダル送信を受けて、1回の送信で登録まで完了させる(Phase 3項目1)。
    検証は`pure.validate_task_modal_fields`(優先度別の必須項目)で行い、
    問題があればブロック単位のエラーとして同じモーダル内に返す。
    登録処理そのものはテキスト経路と同じ`_register_new_task`を呼ぶ
    (登録経路を2本に分けない)。"""
    values = body["view"]["state"]["values"]
    fields = parse_task_modal_values(values)
    errors = validate_task_modal_fields(fields)
    if errors:
        _modal_error_ack(ack, errors)
        return

    # モーダルの入力はすべて文字列で届く。以降の衝突判定・Notion書き込みは数値を
    # 前提とするため、検証を通過した時点で一度だけ変換しておく
    # (`validate_task_modal_fields`が整数であることを保証済み)。
    estimated_mins = int(str(fields["estimated_mins"]).strip())

    tz = ZoneInfo(TIMEZONE)
    scheduled_start_iso = build_scheduled_start_iso(fields["start_date"], fields["start_time"], tz)
    start_dt = datetime.fromisoformat(scheduled_start_iso) if scheduled_start_iso else None
    now = datetime.now(tz)

    if start_dt is not None:
        reject_reason = _validate_start_datetime(start_dt, fields["due_date"], now)
        if reject_reason:
            _modal_error_ack(ack, {MODAL_BLOCK_START_DATE: reject_reason})
            return
        is_past_start = start_dt <= now
        if is_past_start:
            conflict = _find_wip_conflict("", now)
            if conflict:
                _modal_error_ack(
                    ack,
                    {
                        MODAL_BLOCK_START_TIME: (
                            f"「{conflict['task_name']}」が進行中です"
                            f"(経過 {conflict['elapsed_mins']}分)。着手できるのは1件のみです。"
                        )
                    },
                )
                return
        else:
            conflict = _find_schedule_conflict(start_dt, estimated_mins)
            if conflict:
                _modal_error_ack(
                    ack,
                    {
                        MODAL_BLOCK_START_TIME: (
                            f"その時間帯は「{conflict['task_name']}」"
                            f"({conflict['start'].strftime('%H:%M')}〜{conflict['end'].strftime('%H:%M')})で"
                            "埋まっています。別の時刻を指定してください。"
                        )
                    },
                )
                return
    else:
        is_past_start = False

    ack()

    user_id = body["user"]["id"]
    pending_task = {
        "task_name": fields["task_name"],
        "due_date": fields["due_date"],
        "priority": fields["priority"],
        "estimated_mins": estimated_mins,
        "micro_action": fields["micro_action"],
        "scheduled_start": scheduled_start_iso,
        "pm_feedback": "",
    }

    try:
        metadata = json.loads(body["view"].get("private_metadata") or "{}")
    except (TypeError, ValueError):
        metadata = {}

    channel = metadata.get("channel") or CHANNEL_INBOX_ID
    thread_ts = metadata.get("thread_ts")

    if thread_ts is None:
        # `/task` からの新規登録。テキスト経路と同じスレッド構造(ルートメッセージ +
        # スレッド内のカード)にするため、ルートとなるアンカーメッセージを先に投稿する。
        try:
            anchor = client.chat_postMessage(
                channel=channel,
                text=f"📥 <@{user_id}> が `/task` でタスクを登録しました: {pending_task['task_name']}",
            )
        except Exception:
            logger.exception("`/task` 登録のアンカーメッセージ投稿に失敗しました")
            client.chat_postEphemeral(
                channel=channel, user=user_id,
                text="⚠️ タスクの登録に失敗しました。もう一度お試しください。",
            )
            return
        thread_ts = anchor["ts"]

    key = _key(channel, thread_ts)
    _register_new_task(
        client, channel, thread_ts, key, user_id, pending_task, start_dt, is_past_start,
        _time_block_for_hour(start_dt.hour) if start_dt else None,
    )


# Today's overview uses the same guarded handlers as the original task cards.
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
            f"*{title}*\n{task['status']} / 期限: {task.get('due_date') or '未設定'} / "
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


def on_today_page(ack, body, client, respond=None):
    ack()
    try:
        blocks = _today_blocks(body["user"]["id"], int(body["actions"][0]["value"]))
        if respond is not None:
            respond(text="今日のタスク", blocks=blocks, replace_original=True, response_type="ephemeral")
        else:
            client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"],
                                      text="今日のタスク", blocks=blocks)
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
    _skip_today_flow(body, client)


@_serialized_operation
def _skip_today_flow(body, client):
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


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

_HANDLER_REGISTRATIONS = (
    ("event", "message", on_message),
    ("command", "/task", on_task_command),
    ("command", "/today", on_today_command),
    ("action", "today_page", on_today_page),
    ("action", "today_start_task", on_today_action),
    ("action", "today_pause_task", on_today_action),
    ("action", "today_resume_task", on_today_action),
    ("action", "today_complete_task", on_today_action),
    ("action", "today_consult_task", on_today_action),
    ("action", "today_postpone_task", on_today_action),
    ("action", "skip_today", on_skip_today),
    ("view", TASK_MODAL_CALLBACK_ID, on_task_modal_submit),
    ("view", COMPLETE_MODAL_CALLBACK_ID, on_complete_modal_submit),
    ("action", "start_task", on_start),
    ("action", "pause_task", on_pause),
    ("action", "resume_task", on_resume),
    ("action", "complete_task", on_complete),
    ("action", "consult_task", on_consult),
    ("action", "postpone_task", on_postpone),
    ("action", "approve_task", on_approve_task),
    ("action", "modify_task", on_modify_task),
    ("action", "open_task_modal", on_open_task_modal),
)


def configure(settings: Settings) -> None:
    """R-1: os.environ読み取り・Slack/Notion/AnthropicへのI/O・state.json読み込みを
    ここに集約する。main()から呼ばれるまで実行されない(importだけなら副作用ゼロ)。"""
    global SETTINGS, CHANNEL_INBOX_ID, CHANNEL_STANDUP_ID, CHANNEL_ALERTS_ID
    global TIMEZONE, ACCURACY_TOLERANCE, MAX_CONCURRENT_TASKS, STATE_DIR, STATE_FILE
    global app, notion, llm, extractor, postpone_judge, decomposer, start_time_extractor

    NotificationPolicy(settings.work_start, settings.work_end, settings.work_days, settings.notification_level)
    SETTINGS = settings
    CHANNEL_INBOX_ID = settings.channel_inbox_id
    CHANNEL_STANDUP_ID = settings.channel_standup_id
    CHANNEL_ALERTS_ID = settings.channel_alerts_id
    TIMEZONE = settings.timezone
    ACCURACY_TOLERANCE = settings.accuracy_tolerance
    MAX_CONCURRENT_TASKS = settings.max_concurrent_tasks

    STATE_DIR = Path(settings.state_dir)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE = STATE_DIR / "state.json"
    with state_lock():
        STATE.clear()
        STATE.update(_load_state())

    app = App(token=settings.slack_bot_token)
    notion = NotionTaskClient(
        api_key=settings.notion_api_key,
        database_id=settings.notion_database_id,
        data_source_id=settings.notion_data_source_id,
        timezone=settings.timezone,
        pm_feedback_max_chars=settings.pm_feedback_max_chars,
    )
    llm = ChatAnthropic(model=settings.anthropic_model, anthropic_api_key=settings.anthropic_api_key)
    extractor = llm.with_structured_output(TaskExtraction)
    postpone_judge = llm.with_structured_output(PostponeJudgement)
    decomposer = llm.with_structured_output(TaskDecomposition)
    start_time_extractor = llm.with_structured_output(StartTimeExtraction)

    for kind, name, handler in _HANDLER_REGISTRATIONS:
        if kind == "event":
            app.event(name)(handler)
        elif kind == "command":
            app.command(name)(handler)
        elif kind == "view":
            app.view(name)(handler)
        else:
            app.action(name)(handler)


def main():
    settings = Settings.from_env()
    configure(settings)

    global _BOT_USER_ID
    _BOT_USER_ID = app.client.auth_test()["user_id"]

    notion.validate_schema(strict=True)
    _cleanup_orphan_state_tmp_files()
    _gc_stale_active_entries()
    _run_startup_reminder_sweep(app.client)
    logger.info(
        "起動時サイズ: timers=%d, reminders=%d, pending_writes=%d",
        len(STATE.get("timers", {})),
        len(STATE.get("reminders", {})),
        len(STATE.get("pending_writes", {})),
    )

    # N-7: due_date必須化(create_task)より前に作られた幽霊タスクが無いか起動時に確認する。
    try:
        ghost_tasks = notion.get_tasks_missing_due_date()
    except NotionTaskError:
        logger.exception("起動時のDue Date欠落チェックに失敗しました")
    else:
        if ghost_tasks:
            names = "、".join(f"「{t['task_name']}」" for t in ghost_tasks[:10])
            app.client.chat_postMessage(
                channel=CHANNEL_ALERTS_ID,
                text=(
                    f"🚨 Due Dateが未設定の未完了タスクが{len(ghost_tasks)}件あります"
                    "(朝会/夕会/期限巡回のいずれにも現れません)。"
                    f"至急Due Dateを設定してください: {names}"
                ),
            )

    sched = standup_scheduler.start(
        client=app.client,
        notion=notion,
        channel_standup=CHANNEL_STANDUP_ID,
        channel_alerts=CHANNEL_ALERTS_ID,
        timezone=TIMEZONE,
        notification_policy=_notification_policy(),
        skip_task=lambda page_id: STATE.get("notification_skips", {}).get(page_id) == datetime.now(ZoneInfo(TIMEZONE)).date().isoformat(),
    )
    sched.add_job(
        lambda: _flush_pending_writes(app.client),
        IntervalTrigger(minutes=2),
        id="flush_pending_writes",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    # F-1: IntervalTrigger(hours=24)は「起動から24時間後」が初回実行になるため、
    # プロセスが1日より短い周期で再起動される環境では一度も走らない。
    # 起動直後に1回実行し、以降も24時間より短い間隔で回すことで、放置レコードが
    # 永久に残らないようにする(実機で9日前のrunningタイマーが残存していた)。
    sched.add_job(
        _gc_stale_active_entries,
        IntervalTrigger(hours=6),
        id="gc_stale_active_entries",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
        next_run_time=datetime.now(ZoneInfo(TIMEZONE)),
    )
    sched.add_job(
        lambda: _process_due_reminders(app.client),
        IntervalTrigger(minutes=1),
        id="process_due_reminders",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    sched.add_job(
        lambda: _check_long_breaks(app.client),
        IntervalTrigger(minutes=15),
        id="check_long_breaks",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    sched.add_job(
        lambda: _gc_long_running_timers(app.client),
        IntervalTrigger(hours=1),
        id="gc_long_running_timers",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
        next_run_time=datetime.now(ZoneInfo(TIMEZONE)),
    )
    sched.add_job(
        _write_heartbeat,
        IntervalTrigger(minutes=1),
        id="write_heartbeat",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    _write_heartbeat()

    # N-5: グレースフルシャットダウン。docker compose stop/downはSIGTERMを送るため、
    # スケジューラを止めずに強制終了すると、フラッシュジョブ等がNotion書き込み途中で
    # 打ち切られ得る(create_taskは二段階コミットで再実行に対応済みだが、それでも
    # 実行中ジョブの完了を待つほうが安全)。
    socket_handler = SocketModeHandler(app, settings.slack_app_token)

    def _shutdown_scheduler_with_timeout(timeout_seconds: float = _SHUTDOWN_WAIT_SECONDS) -> None:
        """G-12: `sched.shutdown(wait=True)` はタイムアウトを取れないため、ジョブが
        Notion/Slack呼び出しでハングしているとDockerの猶予(stop_grace_period)を超えて
        SIGKILLされ、まさに `_save_state` の途中で殺される。別スレッドで待ち、
        期限内に終わらなければ待機を諦めてstate保存へ進む。"""
        done = threading.Event()

        def _wait():
            try:
                sched.shutdown(wait=True)
            except Exception:
                logger.exception("スケジューラの停止中にエラーが発生しました")
            finally:
                done.set()

        waiter = threading.Thread(target=_wait, name="scheduler-shutdown", daemon=True)
        waiter.start()
        if not done.wait(timeout_seconds):
            logger.warning(
                "スケジューラが%.0f秒以内に停止しませんでした。待機を打ち切ってstateの保存に進みます。",
                timeout_seconds,
            )

    def _graceful_shutdown(signum, frame):
        logger.info("シグナル%sを受信しました。グレースフルシャットダウンを開始します。", signum)
        _shutdown_scheduler_with_timeout()
        try:
            socket_handler.close()
        except Exception:
            logger.exception("SocketModeHandlerの停止中にエラーが発生しました")
        with state_lock():
            _save_state(STATE)
        logger.info("シャットダウンが完了しました。")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _graceful_shutdown)
    signal.signal(signal.SIGINT, _graceful_shutdown)

    socket_handler.start()


if __name__ == "__main__":
    try:
        main()
    except SettingsError as exc:
        # 設定不足は利用者が修正できる起動前エラーなので、長いtracebackではなく
        # 欠落キーと.env.exampleへの案内だけを表示して終了する。
        logger.error("%s", exc)
        raise SystemExit(2) from None

