"""Notion connector for the strict-PM Slack agent.

Exposes NotionTaskClient, a thin wrapper around the official `notion-client`
SDK that maps our fixed task schema onto Notion database properties:
  Task Name (title) / Status (status) / Priority (select) / Due Date (date)
  Estimated Mins (number) / Micro Action (rich_text) / Bottleneck (rich_text)
  PM Feedback (rich_text)

All writes are defensive: unknown/missing DB properties are skipped (not
fatal), unrecognized Status/Priority values are safely mapped to the closest
valid option, and any Notion API failure is wrapped in NotionTaskError with
enough detail for the caller to log and surface to the user.
"""

import functools
import logging
import threading
import time
from datetime import date, datetime
from typing import Optional, List, Dict, Any
from zoneinfo import ZoneInfo

import httpx
from notion_client import Client, APIResponseError

from pure import (
    ACTUAL_SOURCE_SELF_REPORT,
    ACTUAL_SOURCE_TIMER,
    DEFAULT_PM_FEEDBACK_MAX_CHARS,
    PRIORITY_P0,
    PRIORITY_P1,
    PRIORITY_P2,
    STATUS_BLOCKED,
    STATUS_CLARIFYING,
    STATUS_DEFERRED,
    STATUS_DONE,
    STATUS_INBOX,
    STATUS_IN_PROGRESS,
    STATUS_READY,
    TIME_BLOCK_0_7,
    TIME_BLOCK_7_12,
    TIME_BLOCK_12_18,
    TIME_BLOCK_18_24,
    TRANSPORT_NOTION_CODE,
    VALID_PRIORITIES,
    VALID_STATUSES,
    PureValidationError,
    _plain_text,
    _rich_text,
    _title,
    _trim_pm_feedback,
    normalize_priority,
    normalize_status as _pure_normalize_status,
)

logger = logging.getLogger(__name__)


def normalize_status(value: Optional[str], strict: bool = False) -> str:
    """pure.normalize_status()の薄いラッパー。strict=True時、pure.pyはNotion非依存の
    PureValidationErrorを送出するため、ここでNotionTaskErrorに変換して呼び出し元へ伝える
    (pure.pyはnotion_task_clientに依存しない設計のため、変換はこちら側の責務)。"""
    try:
        return _pure_normalize_status(value, strict=strict)
    except PureValidationError as e:
        raise NotionTaskError(str(e)) from e


class NotionTaskError(Exception):
    """Notion APIとのやり取り(スキーマ不整合・APIエラー等)をラップする例外。

    code: 元のAPIResponseError.code(例: "validation_error" / "rate_limited")。
    Notion APIに起因しないローカルな検証エラー(見積もり不正等)の場合はNoneのまま。
    呼び出し元(agent.py)はこのcodeを見て、pending_writesに積んで良いエラーかどうかを
    判定する(リトライ可能な一時エラーのみキュー化し、それ以外は即座に失敗させる)。
    """

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code


def _transport_error_code(exc: BaseException) -> Optional[str]:
    """G-6: 接続断・タイムアウト等のtransport例外にキュー対象コードを付ける。

    httpx.HTTPError は ConnectError / ReadTimeout / RemoteProtocolError 等の基底。
    これらは「Notionに届いたかどうか不明な一時障害」であり、恒久的な拒否
    (validation_error等)とは区別してpending_writesへ積む必要がある。
    transport以外の想定外例外(コードのバグ等)はNoneのままにして即座に顕在化させる。"""
    return TRANSPORT_NOTION_CODE if isinstance(exc, httpx.HTTPError) else None


# ---------------------------------------------------------------------------
# Data Source API (Notion-Version >= 2025-09-03) support
# ---------------------------------------------------------------------------
#
# 2025-09-03 以降の Notion API では、DBは複数の Data Source を持てるようになり、
# スキーマ(properties)・クエリ・ページ作成時の parent は database ではなく
# data source を指定する形に変わった(databases.query は SDK からも削除されている)。
# インストール済み notion-client のバージョンとクライアントが実際に送信する
# Notion-Version ヘッダの両方を見て、新旧どちらのAPI形状を使うか判定する。

_DATA_SOURCE_API_VERSION = "2025-09-03"


def _uses_data_source_api(client: "Client") -> bool:
    """クライアントが送信するNotion-Versionヘッダが2025-09-03以降か判定する。

    2025-09-03以降は Data Source API が必須になり、`databases.query` は
    SDKからも削除されているため、`data_sources` 属性の有無も合わせて確認する。
    """
    notion_version = getattr(getattr(client, "options", None), "notion_version", "") or ""
    has_data_sources_api = hasattr(client, "data_sources") and hasattr(
        client.data_sources, "query"
    )
    return has_data_sources_api and notion_version >= _DATA_SOURCE_API_VERSION


# ---------------------------------------------------------------------------
# Retry with exponential backoff (429 / 5xx)
# ---------------------------------------------------------------------------

_RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_RETRY_BACKOFF_BASE_SECONDS = 1.0

_SCHEMA_CACHE_TTL_SECONDS = 3600


def _synchronized(method):
    """N-4: Notionへのread-modify-write系メソッド(append_pm_feedback等)がボタン操作と
    スケジュールジョブから同時に走ると、片方の更新が消える競合が起きる。まずは全書き込み
    メソッドをインスタンス単位の1本のロックで直列化する(単一プロセス運用が前提のため
    プロセス内ロックで十分。分散ロックは不要)。"""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._write_lock:
            return method(self, *args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# Status / Priority / PROP_* — 定数と正規化関数の実体は pure.py にある(R-1)。
# STATUS_* / PRIORITY_* / TIME_BLOCK_* / normalize_priority / _plain_text / _rich_text /
# _title は上のimportで再エクスポート済み。normalize_status のみ、NotionTaskError変換の
# ためこのファイル冒頭でラップ定義している。
# ---------------------------------------------------------------------------

PROP_TASK_NAME = "Task Name"
PROP_STATUS = "Status"
PROP_PRIORITY = "Priority"
PROP_DUE_DATE = "Due Date"
PROP_ESTIMATED_MINS = "Estimated Mins"
PROP_MICRO_ACTION = "Micro Action"
PROP_BOTTLENECK = "Bottleneck"
PROP_PM_FEEDBACK = "PM Feedback"
PROP_SLACK_USER = "Slack User"
PROP_START_TIME = "Start Time"
PROP_END_TIME = "End Time"
PROP_SCHEDULED_START = "Scheduled Start"
PROP_ACTUAL_MINS = "Actual Mins"
PROP_BREAK_MINS = "Break Mins"
PROP_TIME_BLOCK = "Time Block"
# Phase 2判断2: 新規プロパティ。Select型、選択肢は"timer"/"self_report"の2つのみ。
# Notion側の仕様上、存在しない選択肢はAPIから書き込めないため、この2つを
# 事前にNotion UI側で手動作成しておくこと(README.md参照)。将来3つ目の選択肢を
# 追加する際は、スキーマ更新APIが選択肢リストを丸ごと置き換える点に注意し、
# 既存の2つ("timer"/"self_report")を必ず含めて指定すること。
PROP_ACTUAL_SOURCE = "Actual Source"
PROP_AGENT_REQUEST = "Agent Request"

# G-16: 起動時スキーマ検証で型まで確認するための期待値。プロパティ名が合っていても
# 型が違えば書き込みは実行時にvalidation_errorで落ちるため、名前だけの検証では
# 「起動は通るのに本番で全部落ちる」状態を検出できない。
EXPECTED_PROPERTY_TYPES = {
    PROP_TASK_NAME: "title",
    PROP_STATUS: "status",
    PROP_PRIORITY: "select",
    PROP_DUE_DATE: "date",
    PROP_ESTIMATED_MINS: "number",
    PROP_MICRO_ACTION: "rich_text",
    PROP_BOTTLENECK: "rich_text",
    PROP_PM_FEEDBACK: "rich_text",
    PROP_SLACK_USER: "rich_text",
    PROP_START_TIME: "date",
    PROP_END_TIME: "date",
    PROP_SCHEDULED_START: "date",
    PROP_ACTUAL_MINS: "number",
    PROP_BREAK_MINS: "number",
    PROP_TIME_BLOCK: "select",
    PROP_ACTUAL_SOURCE: "select",
}


class NotionTaskClient:
    def __init__(
        self,
        api_key: str,
        database_id: str,
        data_source_id: Optional[str] = None,
        timezone: str = "Asia/Tokyo",
        pm_feedback_max_chars: int = DEFAULT_PM_FEEDBACK_MAX_CHARS,
    ):
        """R-1: os.environの直読みは廃止。呼び出し元(agent.pyのSettings)が値を渡すこと。"""
        self.client = Client(auth=api_key)
        self.database_id = database_id
        self.data_source_id = data_source_id
        self.tz = ZoneInfo(timezone)
        self.pm_feedback_max_chars = pm_feedback_max_chars
        self._schema_cache: Optional[Dict[str, Any]] = None
        self._schema_cache_at: float = 0.0
        self._write_lock = threading.Lock()

        # 重要: Data Source API対応版のSDK(このプロジェクトのインストール済みバージョンを
        # 含む)では `databases.query` 自体が削除されているため、Data Source APIが必須の
        # 場合に database_id 系呼び出しへ"フォールバック"することはできない
        # (必ずAttributeErrorで壊れる)。そのためdata_source_id未設定時は、DBの
        # data_sources一覧から自動解決を試みる。
        self._use_data_source_api = _uses_data_source_api(self.client)
        if self._use_data_source_api and not self.data_source_id:
            self.data_source_id = self._discover_data_source_id()

    def _discover_data_source_id(self) -> Optional[str]:
        """NOTION_DATA_SOURCE_ID未設定時に、database_idから自動解決を試みる。
        データソースが単一のDBであれば安全に一意特定できる。複数/0件の場合や取得自体に
        失敗した場合はNoneを返し、以降の各操作で明示的なNotionTaskErrorとして顕在化させる
        (「実行時に初めて気づく」事故を避けるため、原因を起動時ログに残す)。"""
        try:
            db = self._call_with_retry(self.client.databases.retrieve, database_id=self.database_id)
        except Exception:
            logger.exception("data_source_id自動解決のためのデータベース取得に失敗しました")
            return None
        sources = db.get("data_sources") or []
        if len(sources) == 1:
            discovered = sources[0]["id"]
            logger.info(
                "NOTION_DATA_SOURCE_IDが未設定のため、DBから自動解決しました: %s", discovered
            )
            return discovered
        logger.error(
            "Notion-Versionが%s以降のためData Source APIが必須ですが、NOTION_DATA_SOURCE_ID"
            "が未設定で、かつDBのデータソースを自動解決できません(検出数=%d)。"
            ".envにNOTION_DATA_SOURCE_IDを明示的に設定してください。"
            "この状態ではNotionへの読み書きがすべて失敗します。",
            _DATA_SOURCE_API_VERSION,
            len(sources),
        )
        return None

    def _today(self) -> date:
        """設定されたタイムゾーンでの本日の日付(naiveなdate.today()は使わない)。"""
        return datetime.now(self.tz).date()

    def _now(self) -> datetime:
        """設定されたタイムゾーンでの現在時刻(naiveなdatetime.now()は使わない)。"""
        return datetime.now(self.tz)

    @staticmethod
    def _call_with_retry(func, *args, **kwargs):
        """Notion API呼び出しを実行し、429/5xxのみ指数バックオフで最大3回リトライする。
        それ以外のAPIResponseError(validation_error等)は即座に呼び出し元へ伝播させる。"""
        attempt = 0
        while True:
            try:
                return func(*args, **kwargs)
            except APIResponseError as e:
                status = getattr(e, "status", None)
                attempt += 1
                if status not in _RETRYABLE_HTTP_STATUS or attempt > _MAX_RETRIES:
                    raise
                backoff = _RETRY_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "Notion API一時エラー(status=%s, code=%s)。%d回目のリトライを%.1f秒後に行います: %s",
                    status, getattr(e, "code", None), attempt, backoff, e,
                )
                time.sleep(backoff)
            except httpx.HTTPError as e:
                # G-6: 接続断・タイムアウトもリトライ対象にする。従来は
                # APIResponseErrorでないためリトライにも乗らず、キューにも積まれず
                # (code=None → "validation"扱い)、その場で失われていた。
                # G-4により非冪等な pages.create はこの経路を通らない
                # (_call_no_retry に分離済み)ため、ここでの再試行は安全。
                attempt += 1
                if attempt > _MAX_RETRIES:
                    raise
                backoff = _RETRY_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "Notionへの接続エラー(%s)。%d回目のリトライを%.1f秒後に行います: %s",
                    type(e).__name__, attempt, backoff, e,
                )
                time.sleep(backoff)

    @staticmethod
    def _call_no_retry(func, *args, **kwargs):
        """G-4: 非冪等な書き込み(`pages.create`)専用。リトライを一切行わない。

        判断: 「リトライしない」を採った。理由:
          - Notionには idempotency key が無く `pages.create` は冪等でない。
            Notion側でページが作られた後に502/504が返ると、リトライのたびに実ページが
            増え、返るのは最後のidだけなので残りはSlackから辿れない孤児になる。
            孤児は Status=Ready + Due Date 付きで残り、朝会・夕会・期限巡回に毎回
            現れるが、カードが無いのでSlack上から完了も削除もできない。
          - 「作成前に既存ページを検索して重複検出する」案は、Notionスキーマに
            Slackのthread_tsを保持するプロパティが無いため現状では実装できない
            (タスク名での照合は、同名タスクの正当な二重登録を誤ってブロックする)。
            恒久対策にはスキーマ追加(例: `Slack Thread` text)が必要で、これは
            スキーマ変更にあたるため承認待ち事項として報告する。
          - リトライを止めても例外の`code`は保持されるため、`_classify_notion_error`は
            従来どおり"queue"に分類し、pending_writes経由で再試行される。その再試行も
            重複を生みうるが、`create_task`の二段階コミット(created_pageチェックポイント)が
            「成功したのにpopできずに死んだ」ケースを吸収する。少なくとも1回の呼び出しで
            最大4ページ作る現状よりは被害が小さい。
        """
        return func(*args, **kwargs)

    def _require_data_source_id(self) -> str:
        if not self.data_source_id:
            raise NotionTaskError(
                "NOTION_DATA_SOURCE_IDが未設定、または自動解決できませんでした。"
                ".envにNOTION_DATA_SOURCE_IDを明示的に設定してください。"
            )
        return self.data_source_id

    # ---- schema-aware safety helpers ----------------------------------

    def _schema_properties(self) -> Dict[str, Any]:
        """DBのプロパティ一覧を取得しキャッシュする(TTL 1時間)。Notion側でのプロパティ追加が
        プロセス再起動なしに反映されるようにするため、一定時間で再取得する。取得全体に失敗した
        場合は空dictを返し、以降のフィルタ処理は「チェックできない=素通し」として既存挙動を維持する。"""
        if self._schema_cache is not None and (
            time.monotonic() - self._schema_cache_at < _SCHEMA_CACHE_TTL_SECONDS
        ):
            return self._schema_cache
        try:
            if self._use_data_source_api:
                source = self._call_with_retry(
                    self.client.data_sources.retrieve,
                    data_source_id=self._require_data_source_id(),
                )
            else:
                source = self._call_with_retry(
                    self.client.databases.retrieve, database_id=self.database_id
                )
            self._schema_cache = source.get("properties", {})
            self._schema_cache_at = time.monotonic()
        except Exception:
            logger.exception(
                "Notionスキーマ(read)取得に失敗しました。プロパティ存在チェックをスキップします。"
            )
            self._schema_cache = self._schema_cache or {}
        return self._schema_cache

    def validate_schema(self, strict: bool = False) -> List[str]:
        """起動時に1回呼び出し、コードが読み書きするプロパティ名・選択肢が実DBスキーマと
        一致するかを検証する。不一致は例外にせず、警告ログとして出力し、問題点のリストを返す。
        (実行時に初めて気づく事故を防ぐための起動時チェック)"""
        issues: List[str] = []
        schema = self._schema_properties()
        if not schema:
            issues.append("Notionスキーマを取得できなかったため、プロパティ検証をスキップしました")
            logger.warning(issues[-1])
            if strict:
                raise NotionTaskError(issues[0])
            return issues

        required_props = {
            PROP_TASK_NAME,
            PROP_STATUS,
            PROP_PRIORITY,
            PROP_DUE_DATE,
            PROP_ESTIMATED_MINS,
            PROP_MICRO_ACTION,
            PROP_BOTTLENECK,
            PROP_PM_FEEDBACK,
            PROP_START_TIME,
            PROP_END_TIME,
            PROP_SCHEDULED_START,
            PROP_ACTUAL_MINS,
            PROP_BREAK_MINS,
            PROP_SLACK_USER,
            PROP_TIME_BLOCK,
            PROP_ACTUAL_SOURCE,
        }
        # Working Time / Time Ratio / Date はNotion側のフォーミュラ(または既存の手動運用領域)
        # であり、エージェントは読み書きしないため required_props に含めない。
        for name in sorted(required_props):
            if name not in schema:
                issues.append(f"プロパティ {name!r} がNotion DBスキーマに存在しません")

        status_options = self._select_or_status_options(schema.get(PROP_STATUS))
        if status_options is not None:
            unknown = VALID_STATUSES - status_options
            for name in sorted(unknown):
                issues.append(
                    f"コードが使用するStatus値 {name!r} がNotion DB側の選択肢に存在しません"
                    f"(DB側の選択肢: {sorted(status_options)})"
                )

        priority_options = self._select_or_status_options(schema.get(PROP_PRIORITY))
        if priority_options is not None:
            unknown = VALID_PRIORITIES - priority_options
            for name in sorted(unknown):
                issues.append(
                    f"コードが使用するPriority値 {name!r} がNotion DB側の選択肢に存在しません"
                    f"(DB側の選択肢: {sorted(priority_options)})"
                )

        actual_source_options = self._select_or_status_options(schema.get(PROP_ACTUAL_SOURCE))
        if actual_source_options is not None:
            unknown = {ACTUAL_SOURCE_TIMER, ACTUAL_SOURCE_SELF_REPORT} - actual_source_options
            for name in sorted(unknown):
                issues.append(
                    f"コードが使用するActual Source値 {name!r} がNotion DB側の選択肢に存在しません"
                    f"(DB側の選択肢: {sorted(actual_source_options)})"
                )

        # G-16: 型の検証。名前と選択肢しか見ていなかったため、例えば "Status" が
        # status型ではなくselect型でも起動時チェックを通過し、実行時に全ての書き込みと
        # クエリが validation_error で落ちていた(原因が分かるのが本番稼働後になる)。
        for name, expected_type in sorted(EXPECTED_PROPERTY_TYPES.items()):
            prop = schema.get(name)
            if not prop:
                continue  # 存在しないことは上の必須プロパティ検査が報告済み
            actual_type = prop.get("type")
            if actual_type is None:
                continue  # 型情報を持たないスキーマ表現(テスト用の簡易スタブ等)は検証対象外
            if actual_type != expected_type:
                issues.append(
                    f"プロパティ {name!r} の型が想定と異なります"
                    f"(想定: {expected_type} / DB側: {actual_type})。"
                    "この状態では該当プロパティへの書き込みが実行時にvalidation_errorで失敗します"
                )

        if strict:
            request_prop = schema.get(PROP_AGENT_REQUEST, {})
            if request_prop.get("type") != "rich_text":
                issues.append("Agent Request (Text) is required for registration recovery")
            options = self._select_or_status_options(schema.get(PROP_TIME_BLOCK))
            expected = {"0:00-7:00", "7:00-12:00", "12:00-18:00", "18:00-24:00"}
            if options is None or not expected <= options:
                issues.append("Time Block options are missing")
            for name, expected_type in EXPECTED_PROPERTY_TYPES.items():
                if schema.get(name, {}).get("type") != expected_type:
                    issues.append(f"{name}: expected type {expected_type}")
            if issues:
                raise NotionTaskError("Notion schema validation failed: " + "; ".join(issues))
        if issues:
            logger.warning(
                "Notionスキーマ検証で%d件の不一致を検出しました:\n%s",
                len(issues),
                "\n".join(f"- {i}" for i in issues),
            )
        else:
            logger.info("Notionスキーマ検証: コードが参照するプロパティ・選択肢はすべて実DBと一致しています")
        return issues

    @staticmethod
    def _select_or_status_options(prop_schema: Optional[Dict[str, Any]]) -> Optional[set]:
        """select/status型プロパティの選択肢名の集合を返す。対象外の型やプロパティ不在時はNone。"""
        if not prop_schema:
            return None
        kind = prop_schema.get("type")
        if kind not in ("select", "status"):
            return None
        options = prop_schema.get(kind, {}).get("options", [])
        return {o["name"] for o in options}

    def _filter_known_properties(self, properties: Dict[str, Any]) -> Dict[str, Any]:
        schema = self._schema_properties()
        if not schema:
            raise NotionTaskError("Notion schema unavailable; refusing partial write", code="transport_error")
        missing = set(properties) - set(schema)
        wrong = [name for name in properties if name in schema and
                 schema[name].get("type") is not None and
                 schema[name]["type"] != next(iter(properties[name]))]
        if missing or wrong:
            raise NotionTaskError(f"Notion schema mismatch: missing={sorted(missing)}, wrong_type={wrong}")
        return properties

    @staticmethod
    def _safe_int(value: Any) -> Optional[int]:
        try:
            return int(value)
        except (TypeError, ValueError):
            logger.warning("数値として解釈できない値です: %r", value)
            return None

    # ---- writes -----------------------------------------------------

    @_synchronized
    def create_task(
        self,
        task_name: Optional[str],
        due_date: Optional[str],
        priority: Optional[str],
        estimated_mins: Optional[int],
        micro_action: Optional[str],
        pm_feedback: str = "",
        status: str = STATUS_READY,
        slack_user_id: Optional[str] = None,
        scheduled_start: Optional[str] = None,
        time_block: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> str:
        safe_status = normalize_status(status)
        safe_priority = normalize_priority(priority)
        # 見積もりは優先度によらず必須(Phase 3、`pure.required_fields_for_priority`
        # 参照)。通常フローではNoneに到達しないが、防御的に許容する(Noneでも例外に
        # せずEstimated Minsプロパティを書かずに作成する)。Time Ratioが計算できない
        # 行になるため、到達した場合は警告ログを残して検知できるようにする。
        safe_mins = self._safe_int(estimated_mins) if estimated_mins is not None else None
        if estimated_mins is not None and safe_mins is None:
            raise NotionTaskError(
                f"estimated_minsが数値として解釈できません: {estimated_mins!r}"
            )
        if safe_mins is None:
            logger.warning(
                "estimated_minsが未設定のままタスクを作成します (task_name=%r)。"
                "見積もりは優先度によらず必須のため、通常フローでは到達しないはずです"
                "(Time Ratioが計算できない行になります)。",
                task_name,
            )

        properties: Dict[str, Any] = {
            PROP_TASK_NAME: _title(task_name),
            PROP_STATUS: {"status": {"name": safe_status}},
            PROP_PRIORITY: {"select": {"name": safe_priority}},
            PROP_MICRO_ACTION: _rich_text(micro_action),
        }
        if safe_mins is not None:
            properties[PROP_ESTIMATED_MINS] = {"number": safe_mins}
        if not due_date:
            # N-7: due_date無しで作成すると、朝会/夕会/期限巡回のいずれのDue Dateフィルタにも
            # 引っかからない「幽霊タスク」になる。警告ログだけで済ませず作成自体を拒否する。
            raise NotionTaskError(f"due_dateが指定されていません (task_name={task_name!r})")
        properties[PROP_DUE_DATE] = {"date": {"start": due_date}}
        if pm_feedback:
            properties[PROP_PM_FEEDBACK] = _rich_text(pm_feedback)
        if slack_user_id:
            properties[PROP_SLACK_USER] = _rich_text(slack_user_id)
        if scheduled_start:
            properties[PROP_SCHEDULED_START] = {"date": {"start": scheduled_start}}
        if time_block:
            properties[PROP_TIME_BLOCK] = {"select": {"name": time_block}}

        if request_id:
            existing = self._query_all({"property": PROP_AGENT_REQUEST,
                                        "rich_text": {"equals": request_id}})
            if existing:
                return existing[0]["id"]
            properties[PROP_AGENT_REQUEST] = _rich_text(request_id)
        properties = self._filter_known_properties(properties)

        try:
            parent = (
                {"data_source_id": self._require_data_source_id()}
                if self._use_data_source_api
                else {"database_id": self.database_id}
            )
            # G-4: 非冪等なためリトライしない(_call_no_retryのdocstring参照)。
            page = self._call_no_retry(self.client.pages.create, parent=parent, properties=properties)
        except APIResponseError as e:
            logger.exception("Notionタスク作成に失敗しました (task_name=%r)", task_name)
            raise NotionTaskError(f"Notionタスク作成に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionタスク作成で予期しないエラーが発生しました (task_name=%r)", task_name)
            raise NotionTaskError(
                f"Notionタスク作成で予期しないエラーが発生しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e
        return page["id"]

    @_synchronized
    def update_status(self, page_id: str, status: str) -> None:
        safe_status = normalize_status(status, strict=True)
        properties = self._filter_known_properties({PROP_STATUS: {"status": {"name": safe_status}}})
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "ステータス更新に必要なプロパティ(Status)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notionステータス更新に失敗しました (page_id=%r, status=%r)", page_id, safe_status)
            raise NotionTaskError(f"Notionステータス更新に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionステータス更新に失敗しました (page_id=%r, status=%r)", page_id, safe_status)
            raise NotionTaskError(
                f"Notionステータス更新に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def update_due_date(self, page_id: str, due_date: str) -> None:
        if not due_date:
            logger.warning("空のdue_dateが渡されたため、Due Date更新をスキップします")
            return
        properties = self._filter_known_properties({PROP_DUE_DATE: {"date": {"start": due_date}}})
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "締切更新に必要なプロパティ(Due Date)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notion締切更新に失敗しました (page_id=%r, due_date=%r)", page_id, due_date)
            raise NotionTaskError(f"Notion締切更新に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notion締切更新に失敗しました (page_id=%r, due_date=%r)", page_id, due_date)
            raise NotionTaskError(
                f"Notion締切更新に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def update_bottleneck(self, page_id: str, text: str) -> None:
        properties = self._filter_known_properties({PROP_BOTTLENECK: _rich_text(text)})
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "ボトルネック更新に必要なプロパティ(Bottleneck)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notionボトルネック更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notionボトルネック更新に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionボトルネック更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notionボトルネック更新に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def record_completion(
        self,
        page_id: str,
        start_time: str,
        end_time: str,
        actual_mins: int,
        break_mins: Optional[int] = None,
        actual_source: Optional[str] = None,
    ) -> None:
        """完了時にStart Time/End Time/Actual Mins/Break Minsを一括書き込みする。
        Working Time/Time Ratioはフォーミュラのため触らない(Actual Minsを書けば自動的に反映される)。

        判断2: break_minsは実測(タイマー)が無い自己申告のみの記録ではNoneを渡せる。
        その場合Break Minsプロパティ自体を書き込まない(「0分=休憩しなかった」という
        誤った断定を防ぐ。未入力のまま=不明、として扱う)。

        actual_sourceは実績の出所("timer"/"self_report")。Noneの場合はActual Source
        プロパティ自体を書き込まない(既存行を一括で埋め戻さない。空=出所不明のまま
        残すのが正確な記録という判断による)。Actual Sourceプロパティが未作成の
        Notion DBでは`_filter_known_properties`が黙ってスキップするため、
        このプロパティ追加前の呼び出し元との後方互換も保たれる。"""
        props: Dict[str, Any] = {
            PROP_START_TIME: {"date": {"start": start_time}},
            PROP_END_TIME: {"date": {"start": end_time}},
            PROP_ACTUAL_MINS: {"number": actual_mins},
        }
        if break_mins is not None:
            props[PROP_BREAK_MINS] = {"number": break_mins}
        if actual_source is not None:
            props[PROP_ACTUAL_SOURCE] = {"select": {"name": actual_source}}
        properties = self._filter_known_properties(props)
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "実績記録に必要なプロパティ(Start Time / End Time / Actual Mins)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notion実績記録に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notion実績記録に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notion実績記録に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notion実績記録に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def complete_task(
        self,
        page_id: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        actual_mins: Optional[int] = None,
        break_mins: Optional[int] = None,
        actual_source: Optional[str] = None,
    ) -> None:
        """R-04: Status=Doneと実績(Start/End Time, Actual/Break Mins)を1回の
        pages.updateにまとめて書き込む。以前はupdate_status()とrecord_completion()の
        2回の別々のAPIコールに分かれており、1回目成功・2回目失敗で「Notion上は
        Doneなのに実績は未記録」という半端な状態が生まれ、しかもその2回目が
        呼び出し元でtry/exceptに包まれていなかったためユーザーに一切通知されない
        まま処理が消える(サイレントno-op)というバグがあった(agent.on_completeが
        `ack()`済みの後に無防備なraiseで処理を落としていた)。単一コールにすることで
        半端な状態そのものを構造的に無くす。actual_minsがNoneの場合(計測データが
        存在しない完了)はStatusのみを書き込む。

        判断2: break_minsは実測が無い場合Noneを渡せる。その場合Break Minsプロパティ
        自体を書き込まない(record_completionと同じ理由)。actual_sourceも同様に、
        Noneなら書き込まない(既存行の一括埋め戻し防止。record_completionのdocstring
        参照)。"""
        properties: Dict[str, Any] = {PROP_STATUS: {"status": {"name": STATUS_DONE}}}
        if actual_mins is not None:
            properties[PROP_START_TIME] = {"date": {"start": start_time}}
            properties[PROP_END_TIME] = {"date": {"start": end_time}}
            properties[PROP_ACTUAL_MINS] = {"number": actual_mins}
            if break_mins is not None:
                properties[PROP_BREAK_MINS] = {"number": break_mins}
            if actual_source is not None:
                properties[PROP_ACTUAL_SOURCE] = {"select": {"name": actual_source}}
        properties = self._filter_known_properties(properties)
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "完了処理に必要なプロパティ(Status)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notion完了処理の書き込みに失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notion完了処理の書き込みに失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notion完了処理の書き込みに失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notion完了処理の書き込みに失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def update_scheduled_start(self, page_id: str, scheduled_start: str, time_block: str) -> None:
        """延期後の再スケジュール(C-3)用: 既存ページのScheduled Start/Time Blockのみ更新する。"""
        properties = self._filter_known_properties(
            {
                PROP_SCHEDULED_START: {"date": {"start": scheduled_start}},
                PROP_TIME_BLOCK: {"select": {"name": time_block}},
            }
        )
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "稼働開始時刻の更新に必要なプロパティ(Scheduled Start / Time Block)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notion稼働開始時刻の更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notion稼働開始時刻の更新に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notion稼働開始時刻の更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notion稼働開始時刻の更新に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def clear_schedule(self, page_id: str) -> None:
        """延期承認時(C-3)用: Scheduled Start / Time Blockを空にする。"""
        properties = self._filter_known_properties(
            {
                PROP_SCHEDULED_START: {"date": None},
                PROP_TIME_BLOCK: {"select": None},
            }
        )
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "スケジュールのクリアに必要なプロパティ(Scheduled Start / Time Block)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("Notion稼働開始時刻のクリアに失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notion稼働開始時刻のクリアに失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notion稼働開始時刻のクリアに失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notion稼働開始時刻のクリアに失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    @_synchronized
    def append_pm_feedback(self, page_id: str, text: str) -> None:
        try:
            page = self._call_with_retry(self.client.pages.retrieve, page_id=page_id)
        except APIResponseError as e:
            logger.exception("Notionページ取得に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notionページ取得に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionページ取得に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notionページ取得に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

        existing = _plain_text(page.get("properties", {}).get(PROP_PM_FEEDBACK))
        stamp = self._now().strftime("%Y-%m-%d %H:%M")
        entry = f"[{stamp}] {text}"
        combined = f"{existing}\n{entry}" if existing else entry
        # R-2: 上限超過分は「新しいエントリ」ではなく「古いエントリ」から削除する
        # (append前ではなくafterで切り詰めることで、常に最新のエントリを残す)。
        combined = _trim_pm_feedback(combined, self.pm_feedback_max_chars)

        properties = self._filter_known_properties({PROP_PM_FEEDBACK: _rich_text(combined)})
        if not properties:
            # G-5: ここでreturn(=None)すると成功と区別できず、呼び出し元は
            #「書けた」と誤認する(ローカル状態だけ進み、Notionは元のまま)。
            raise NotionTaskError(
                "PM Feedback更新に必要なプロパティ(PM Feedback)がNotion DBに存在しないため書き込めません。"
                "Notion側でプロパティ名が変更されていないか確認してください。"
            )
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except APIResponseError as e:
            logger.exception("NotionのPM Feedback更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"NotionのPM Feedback更新に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("NotionのPM Feedback更新に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"NotionのPM Feedback更新に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e

    # ---- reads --------------------------------------------------------

    def _parse_page(self, page: Dict[str, Any]) -> Dict[str, Any]:
        props = page["properties"]
        return {
            "id": page["id"],
            "task_name": _plain_text(props.get(PROP_TASK_NAME)),
            "status": _plain_text(props.get(PROP_STATUS)),
            "priority": _plain_text(props.get(PROP_PRIORITY)),
            "due_date": _plain_text(props.get(PROP_DUE_DATE)),
            "estimated_mins": _plain_text(props.get(PROP_ESTIMATED_MINS)),
            "micro_action": _plain_text(props.get(PROP_MICRO_ACTION)),
            "bottleneck": _plain_text(props.get(PROP_BOTTLENECK)),
            "scheduled_start": _plain_text(props.get(PROP_SCHEDULED_START)),
            "slack_user": _plain_text(props.get(PROP_SLACK_USER)),
        }

    def get_task(self, page_id: str) -> Dict[str, Any]:
        try:
            page = self._call_with_retry(self.client.pages.retrieve, page_id=page_id)
        except APIResponseError as e:
            logger.exception("Notionタスク取得に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(f"Notionタスク取得に失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionタスク取得に失敗しました (page_id=%r)", page_id)
            raise NotionTaskError(
                f"Notionタスク取得に失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e
        return self._parse_page(page)

    def _query_all(self, filter_obj: Dict[str, Any]) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        cursor = None
        try:
            while True:
                kwargs = {"filter": filter_obj}
                if cursor:
                    kwargs["start_cursor"] = cursor
                if self._use_data_source_api:
                    resp = self._call_with_retry(
                        self.client.data_sources.query,
                        data_source_id=self._require_data_source_id(),
                        **kwargs,
                    )
                else:
                    resp = self._call_with_retry(
                        self.client.databases.query, database_id=self.database_id, **kwargs
                    )
                results.extend(self._parse_page(p) for p in resp["results"])
                if not resp.get("has_more"):
                    break
                cursor = resp.get("next_cursor")
        except APIResponseError as e:
            logger.exception("Notionクエリに失敗しました (filter=%r)", filter_obj)
            raise NotionTaskError(f"Notionクエリに失敗しました: {e}", code=getattr(e, "code", None)) from e
        except Exception as e:
            logger.exception("Notionクエリに失敗しました (filter=%r)", filter_obj)
            raise NotionTaskError(
                f"Notionクエリに失敗しました: {type(e).__name__}: {e}", code=_transport_error_code(e)
            ) from e
        return results

    @_synchronized
    def defer_task(self, page_id: str) -> None:
        properties = self._filter_known_properties({
            PROP_STATUS: {"status": {"name": STATUS_DEFERRED}},
            PROP_SCHEDULED_START: {"date": None},
            PROP_TIME_BLOCK: {"select": None},
        })
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except Exception as exc:
            raise NotionTaskError(str(exc), code=getattr(exc, "code", None) or _transport_error_code(exc)) from exc

    def get_today_tasks(self, user_id: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
        today = today or self._today()
        return self._query_all({"and": [
            {"property": PROP_SLACK_USER, "rich_text": {"equals": user_id}},
            {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
            {"or": [
                {"property": PROP_DUE_DATE, "date": {"on_or_before": today.isoformat()}},
                {"property": PROP_SCHEDULED_START, "date": {"equals": today.isoformat()}},
                {"property": PROP_STATUS, "status": {"equals": STATUS_IN_PROGRESS}},
            ]},
        ]})

    def get_tasks_due_today(self, today: Optional[date] = None) -> List[Dict[str, Any]]:
        today = today or self._today()
        filter_obj = {
            "and": [
                {"property": PROP_DUE_DATE, "date": {"equals": today.isoformat()}},
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
            ]
        }
        return self._query_all(filter_obj)

    def get_today_stats(self, today: Optional[date] = None) -> Dict[str, Any]:
        today = today or self._today()
        due_filter = {"property": PROP_DUE_DATE, "date": {"equals": today.isoformat()}}
        all_due = self._query_all(due_filter)
        done = [t for t in all_due if t["status"] == STATUS_DONE]
        incomplete = [t for t in all_due if t["status"] != STATUS_DONE]
        total = len(all_due)
        rate = round(len(done) / total * 100) if total else None
        return {"total": total, "done": len(done), "incomplete": incomplete, "rate": rate}

    def get_scheduled_tasks(self) -> List[Dict[str, Any]]:
        """未完了かつScheduled Startが設定済みのタスクを取得する(開始時刻の衝突検知用)。"""
        filter_obj = {
            "and": [
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
                {"property": PROP_SCHEDULED_START, "date": {"is_not_empty": True}},
            ]
        }
        return self._query_all(filter_obj)

    def get_tasks_missing_due_date(self) -> List[Dict[str, Any]]:
        """N-7: 起動時チェック用。Due Dateが空の未完了タスクを検出する
        (create_task()がdue_date必須化される前に作られた幽霊タスクの救出のため)。"""
        filter_obj = {
            "and": [
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
                {"property": PROP_DUE_DATE, "date": {"is_empty": True}},
            ]
        }
        return self._query_all(filter_obj)

    def get_overdue_open_tasks(self, today: Optional[date] = None) -> List[Dict[str, Any]]:
        today = today or self._today()
        filter_obj = {
            "and": [
                {"property": PROP_DUE_DATE, "date": {"before": today.isoformat()}},
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_BLOCKED}},
                {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DEFERRED}},
            ]
        }
        return self._query_all(filter_obj)
