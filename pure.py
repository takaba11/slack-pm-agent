"""副作用のない純関数とスキーマ定数の集約モジュール(R-1)。

Slack/Notion/Anthropicへの通信、環境変数の読み取り、ファイルI/Oを一切行わない。
`agent.py` と `notion_task_client.py` はこのモジュールに依存するが、このモジュール自身は
それらに依存しない(依存の向きは常に pure.py が最下層)。

受け入れ条件: `env -i PATH=$PATH python -c "import pure"` が(環境変数・ネットワークなしで)成功すること。
"""

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Notion Status / Priority / Time Block — スキーマ定数と正規化
# ---------------------------------------------------------------------------

# 実DB(タスク管理DB, Status = status型)の選択肢: Ready / Clarifying / Inbox /
# In Progress / Blocked / Deferred / Done。
STATUS_READY = "Ready"
STATUS_IN_PROGRESS = "In Progress"
STATUS_DONE = "Done"
STATUS_BLOCKED = "Blocked"
STATUS_DEFERRED = "Deferred"
STATUS_INBOX = "Inbox"
STATUS_CLARIFYING = "Clarifying"

VALID_STATUSES = {
    STATUS_READY,
    STATUS_IN_PROGRESS,
    STATUS_DONE,
    STATUS_BLOCKED,
    STATUS_DEFERRED,
    STATUS_INBOX,
    STATUS_CLARIFYING,
}

_STATUS_ALIASES = {
    "to do": STATUS_READY,
    "todo": STATUS_READY,
    "not started": STATUS_READY,
    "ready": STATUS_READY,
    "未着手": STATUS_READY,
    "未開始": STATUS_READY,
    "着手可能": STATUS_READY,
    "inbox": STATUS_INBOX,
    "clarifying": STATUS_CLARIFYING,
    "確認中": STATUS_CLARIFYING,
    "in progress": STATUS_IN_PROGRESS,
    "進行中": STATUS_IN_PROGRESS,
    "着手中": STATUS_IN_PROGRESS,
    "done": STATUS_DONE,
    "完了": STATUS_DONE,
    "blocked": STATUS_BLOCKED,
    "ブロック": STATUS_BLOCKED,
    "ブロック中": STATUS_BLOCKED,
    "保留": STATUS_BLOCKED,
    "deferred": STATUS_DEFERRED,
    "延期": STATUS_DEFERRED,
    "postponed": STATUS_DEFERRED,
}

PRIORITY_P0 = "P0 (当日必須)"
PRIORITY_P1 = "P1 (週内必須)"
PRIORITY_P2 = "P2 (余力があれば)"

VALID_PRIORITIES = {PRIORITY_P0, PRIORITY_P1, PRIORITY_P2}

_PRIORITY_ALIASES = {
    "high": PRIORITY_P0,
    "urgent": PRIORITY_P0,
    "高": PRIORITY_P0,
    "p0": PRIORITY_P0,
    "medium": PRIORITY_P1,
    "mid": PRIORITY_P1,
    "中": PRIORITY_P1,
    "p1": PRIORITY_P1,
    "low": PRIORITY_P2,
    "低": PRIORITY_P2,
    "p2": PRIORITY_P2,
}

# Time Block(Select)の選択肢。全24時間を網羅する。
TIME_BLOCK_0_7 = "0:00-7:00"
TIME_BLOCK_7_12 = "7:00-12:00"
TIME_BLOCK_12_18 = "12:00-18:00"
TIME_BLOCK_18_24 = "18:00-24:00"

# Actual Source(Select)の選択肢(Phase 2判断2)。実績(Actual Mins)の出所を区別する。
# timer=タイマー計測(ボタン操作)由来、self_report=テキストでの自己申告由来。
# 既存行(このプロパティ追加前に完了したタスク)は意図的に空のまま残す
# (出所不明なものへ`timer`を一括で埋め戻すと、実際には自己申告だった記録まで
# タイマー実測扱いになり、見積補正の精度をかえって損なうため)。
ACTUAL_SOURCE_TIMER = "timer"
ACTUAL_SOURCE_SELF_REPORT = "self_report"


class PureValidationError(Exception):
    """normalize_status(strict=True)専用の軽量例外。notion_task_client.NotionTaskErrorは
    pure.pyが依存してはいけない側(notion_task_client)のクラスなので、ここでは使わない。
    notion_task_client側でこの例外をNotionTaskErrorに変換して再送出する。"""


def normalize_status(value: Optional[str], strict: bool = False) -> str:
    """Statusを実DBの選択肢(Ready/Clarifying/Inbox/In Progress/Blocked/Deferred/Done)
    のいずれかに安全にマッピングする。

    strict=True の場合、未知の値は STATUS_READY にフォールバックせず PureValidationError を
    送出する(書き込みパスで不正な値を静かに握り潰さないため)。読み取りパス等、フォール
    バックのほうが安全な箇所では strict=False(既定)のままにすること。
    """
    if not value:
        if strict:
            raise PureValidationError("Statusが空です")
        return STATUS_READY
    v = value.strip()
    if v in VALID_STATUSES:
        return v
    mapped = _STATUS_ALIASES.get(v.lower())
    if mapped:
        return mapped
    if strict:
        raise PureValidationError(f"未知のStatus値 {value!r} です。有効な値: {sorted(VALID_STATUSES)}")
    return STATUS_READY


def normalize_priority(value: Optional[str]) -> str:
    """Priorityを P0(当日必須)/P1(週内必須)/P2(余力があれば)のいずれかに安全にマッピングする
    (不明な場合はP1)。"""
    if not value:
        return PRIORITY_P1
    v = value.strip()
    if v in VALID_PRIORITIES:
        return v
    mapped = _PRIORITY_ALIASES.get(v.lower())
    if mapped:
        return mapped
    return PRIORITY_P1


# ---------------------------------------------------------------------------
# Phase 3項目3: 優先度別の必須項目
# ---------------------------------------------------------------------------
# 実機ではP2タスクにもP0と同じ密度で詰めており過剰だった。ただし過剰だったのは
# 「5分着手アクション」への詰めの部分であり、そこをP0限定にすることで解決する。
#
# 見積もり(estimated_mins)は優先度によらず常に必須とする:
#   - 見積もりを出す行為自体がタスクを具体化させる効果を持つ
#   - 空のままだとNotion側のTime Ratio(= Working Time / Estimated Mins)が
#     計算できず、将来の見積補正で使えない行になる
#
# 稼働開始(scheduled_start)はP0/P1のみ必須。P2(余力があれば)は着手予定を
# 立てずに登録できる — これがP2の登録摩擦をいちばん下げる。

REQUIRED_FIELDS_P0 = frozenset(
    {"task_name", "due_date", "priority", "estimated_mins", "micro_action", "scheduled_start"}
)
REQUIRED_FIELDS_P1 = frozenset({"task_name", "due_date", "priority", "estimated_mins", "scheduled_start"})
REQUIRED_FIELDS_P2 = frozenset({"task_name", "due_date", "priority", "estimated_mins"})

# TaskExtraction(LLM抽出モデル)が持つフィールド。scheduled_startは別フェーズ
# (稼働開始時刻の確定)で扱うためこの集合には含まれない。
TASK_EXTRACTION_FIELDS = frozenset({"task_name", "due_date", "priority", "estimated_mins", "micro_action"})


def required_fields_for_priority(priority: Optional[str]) -> "frozenset[str]":
    """優先度に応じて必須となるフィールド名の集合を返す(scheduled_startを含む)。

    | 優先度 | 必須項目 |
    |---|---|
    | P0 | タスク名・締切・見積・5分着手アクション・稼働開始 |
    | P1 | タスク名・締切・見積・稼働開始 |
    | P2 | タスク名・締切・見積 |

    (priority自体はどの区分でも必須。どの行が適用されるかを決めるため。)

    priorityがまだ未確定(None)の間は、どの区分になるか分からないため最も厳格な
    P0の要件にフォールバックする(安全側 — 必須項目を早まって緩めない)。"""
    if priority is None:
        return REQUIRED_FIELDS_P0
    normalized = normalize_priority(priority)
    if normalized == PRIORITY_P1:
        return REQUIRED_FIELDS_P1
    if normalized == PRIORITY_P2:
        return REQUIRED_FIELDS_P2
    return REQUIRED_FIELDS_P0


def required_extraction_fields_for_priority(priority: Optional[str]) -> "frozenset[str]":
    """`required_fields_for_priority`のうち、TaskExtractionが持つフィールドだけを
    返す(scheduled_startを除く)。TaskExtractionのバリデータが使う。"""
    return required_fields_for_priority(priority) & TASK_EXTRACTION_FIELDS


def requires_scheduled_start(priority: Optional[str]) -> bool:
    """稼働開始時刻の確定が必須な優先度か(P0/P1=True、P2=False)。"""
    return "scheduled_start" in required_fields_for_priority(priority)


def _time_block_for_hour(hour: int) -> str:
    """開始時刻の「時」からTime Blockを自動判定する。全24時間を網羅しているため、
    判定漏れが起きた場合は実装バグとして例外にする。"""
    if 0 <= hour <= 6:
        return TIME_BLOCK_0_7
    if 7 <= hour <= 11:
        return TIME_BLOCK_7_12
    if 12 <= hour <= 17:
        return TIME_BLOCK_12_18
    if 18 <= hour <= 23:
        return TIME_BLOCK_18_24
    raise ValueError(f"想定外の時刻です(実装バグ): hour={hour!r}")


# ---------------------------------------------------------------------------
# Notion property (de)serialization
# ---------------------------------------------------------------------------

def _title(value: Optional[str]) -> Dict[str, Any]:
    safe = (value or "(無題タスク)")[:2000]
    return {"title": [{"text": {"content": safe}}]}


def _rich_text(value: Optional[str]) -> Dict[str, Any]:
    """Notionのrich_textは1要素あたり2000文字が上限のため、2000文字ごとに複数要素へ
    分割する(R-2)。1プロパティ最大100要素の制約があるため先頭100チャンクに制限する
    (それ以上は`append_pm_feedback`側の文字数上限トリムで実質発生しない)。"""
    s = value or ""
    chunks = [s[i : i + 2000] for i in range(0, len(s), 2000)][:100]
    if not chunks:
        chunks = [""]
    return {"rich_text": [{"text": {"content": c}} for c in chunks]}


def _plain_text(prop: Optional[Dict[str, Any]]) -> str:
    if not prop:
        return ""
    kind = prop.get("type")
    if kind == "title":
        return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    if kind == "rich_text":
        return "".join(t.get("plain_text", "") for t in prop.get("rich_text", []))
    if kind == "select":
        sel = prop.get("select")
        return sel.get("name", "") if sel else ""
    if kind == "status":
        st = prop.get("status")
        return st.get("name", "") if st else ""
    if kind == "date":
        d = prop.get("date")
        return d.get("start", "") if d else ""
    if kind == "number":
        n = prop.get("number")
        return "" if n is None else str(n)
    return ""


# ---------------------------------------------------------------------------
# PM Feedback trimming (R-2) — 古いエントリから削除し、最新を残す
# ---------------------------------------------------------------------------

DEFAULT_PM_FEEDBACK_MAX_CHARS = 8000
_PM_FEEDBACK_TRUNCATION_NOTICE = "[...古いフィードバックは文字数上限により削除されました...]"
_PM_FEEDBACK_ENTRY_START_RE = re.compile(r"(?=^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] )", re.MULTILINE)


def _split_pm_feedback_entries(text: str) -> List[str]:
    """`[YYYY-MM-DD HH:MM] ...`で始まるエントリ単位に分割する。フォーマット外のテキスト
    (移行前の旧データ等)は1つの不可分なエントリとして扱う。"""
    if not text:
        return []
    starts = [m.start() for m in _PM_FEEDBACK_ENTRY_START_RE.finditer(text)]
    if not starts:
        return [text]
    starts.append(len(text))
    return [text[starts[i] : starts[i + 1]] for i in range(len(starts) - 1)]


def _trim_pm_feedback(text: str, max_chars: int = DEFAULT_PM_FEEDBACK_MAX_CHARS) -> str:
    """PM Feedbackが上限を超えたら、エントリ単位で古い方から削除し最新を残す(R-2)。
    行の途中では切らない。

    最新の1エントリ自体が単独でmax_charsを超える場合、エントリを全て捨てても上限を
    下回らずループが空になる。その場合は全消しにせず、テキスト全体の末尾
    (=最新エントリの後半)をmax_charsに収まるだけ残す。「最新を優先して残す」という
    方針を、単一巨大エントリのケースでも一貫させるため。"""
    if len(text) <= max_chars:
        return text
    entries = _split_pm_feedback_entries(text)
    notice = _PM_FEEDBACK_TRUNCATION_NOTICE + "\n"
    while entries and len(notice + "".join(entries)) > max_chars:
        entries.pop(0)
    if not entries:
        tail_budget = max(0, max_chars - len(notice))
        if tail_budget == 0:
            return _PM_FEEDBACK_TRUNCATION_NOTICE
        return notice + text[-tail_budget:]
    return notice + "".join(entries)


# ---------------------------------------------------------------------------
# Robust JSON extraction (fallback path when structured output parsing fails)
# ---------------------------------------------------------------------------

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_JSON_DECODER = json.JSONDecoder()


def extract_json_from_text(text: str) -> Dict[str, Any]:
    """Claude のレスポンステキストから JSON オブジェクトを堅牢に抽出する。
    以下の順で試行する:
      1. テキスト全体をそのまま json.loads
      2. ```json ... ``` / ``` ... ``` のマークダウンコードブロック内をそのままjson.loads
      3. 前後に説明文が混ざっていても、最初に現れる '{' から json.JSONDecoder().raw_decode()
         でオブジェクトの境界を確定する(自前のブレースカウントは文字列リテラル内の '}' を
         誤検出するため、Pythonの正規のJSONパーサに境界判定を委ねる)
    """
    if not text or not text.strip():
        raise ValueError("空のレスポンスからJSONを抽出できません")

    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass

    fence_match = _JSON_FENCE_RE.search(text)
    if fence_match:
        try:
            return json.loads(fence_match.group(1))
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    while start != -1:
        try:
            obj, _end = _JSON_DECODER.raw_decode(text, start)
            return obj
        except json.JSONDecodeError:
            start = text.find("{", start + 1)

    raise ValueError(f"レスポンスからJSONを抽出できませんでした: {text[:300]!r}")


# ---------------------------------------------------------------------------
# Notion write queue — エラー分類・重複排除キー・バックオフ (Phase 2-9 / C-4)
# ---------------------------------------------------------------------------

# 2-8のリトライ(429/5xx、最大3回)を使い切ってもなお失敗した場合のみ、ここに列挙した
# コードに限りpending_writesへ積む(ホワイトリスト方式。未知のコードは積まない側に倒す)。
# G-6: HTTPレスポンスすら返らない接続断・タイムアウト(httpx.ConnectError /
# ReadTimeout 等)に付ける内部コード。APIResponseErrorではないためNotion由来の
# codeが無く、そのままだと code=None → "validation" と誤分類されてキューされずに
# 破棄されていた(登録内容ごと失われ、ユーザーには「Notionがデータを拒否しました」と
# 表示される)。503で来れば救済されるのに最も頻度の高い接続断だけ救済されない、
# という書き込みキューの存在意義に反する状態だったため、明示的に一時障害として扱う。
TRANSPORT_NOTION_CODE = "transport_error"

QUEUEABLE_NOTION_CODES = {
    "rate_limited",
    "internal_server_error",
    "service_unavailable",
    "bad_gateway",
    "gateway_timeout",
    "database_connection_unavailable",
    TRANSPORT_NOTION_CODE,
}
AUTH_NOTION_CODES = {"unauthorized", "restricted_resource"}
NOT_FOUND_NOTION_CODE = "object_not_found"

PENDING_WRITE_BACKOFF_MINUTES = [2, 8, 30, 120, 360]
PENDING_WRITE_MAX_ATTEMPTS = 10


def _classify_notion_error(error: Any) -> str:
    """errorの`code`属性を見て "queue" / "auth" / "not_found" / "validation" のいずれかに
    分類する。未知のcode(Noneを含む)は安全側に倒し "validation"(=キューに積まず即座に
    失敗させる)とする。NotionTaskError型を直接importしない(pure.pyはnotion_task_clientに
    依存しないため)ダックタイピング。

    G-6での判断: 「code が無い例外は既定でキュー対象にする」という案は採らなかった。
    code=None には transport 例外だけでなく、ローカルで検出する恒久的な拒否
    (見積もりが数値でない / due_date 未指定 / プロパティがスキーマに無い 等)も
    含まれており、既定を反転させるとそれらがリトライ上限まで再試行され続けてしまう。
    代わりに notion_task_client 側で transport 例外に TRANSPORT_NOTION_CODE を
    明示的に付け、キュー対象であることを型ではなくコードで表現する。"""
    code = getattr(error, "code", None)
    if code in QUEUEABLE_NOTION_CODES:
        return "queue"
    if code in AUTH_NOTION_CODES:
        return "auth"
    if code == NOT_FOUND_NOTION_CODE:
        return "not_found"
    return "validation"


def _next_pending_write_delay_minutes(attempts: int) -> int:
    idx = min(max(attempts - 1, 0), len(PENDING_WRITE_BACKOFF_MINUTES) - 1)
    return PENDING_WRITE_BACKOFF_MINUTES[idx]


# G-7: 「最新の値だけ残す」上書き重複排除をしてはいけないop。
# append_pm_feedbackは追記セマンティクスであり、page_idだけでdedupeすると
# 相談フィードバックと延期承認フィードバックが1件に潰れて片方が永久に失われる。
_APPEND_SEMANTICS_OPS = {"append_pm_feedback"}


def _pending_write_key(op: str, payload: Dict[str, Any], channel: str, thread_ts: str) -> str:
    """C-4-c: 重複排除キー。create_taskはpage_idを持たないため、1スレッドにつき常に1件だけ
    キューに残るよう channel:thread_ts をキーにする(二重登録に対する最後の防波堤)。
    それ以外のopはpage_id単位で重複排除する。

    G-7: 追記セマンティクスのop(append_pm_feedback)は、内容ハッシュもキーに含めて
    別内容が潰れないようにする。完全に同一の内容の再キューは従来どおり1件に潰す
    (無限増殖の防止)。"""
    if op == "create_task":
        return f"create_task:{channel}:{thread_ts}"
    if op in _APPEND_SEMANTICS_OPS:
        digest = hashlib.sha256(str(payload.get("text", "")).encode("utf-8")).hexdigest()[:12]
        return f"{op}:{payload.get('page_id', '')}:{digest}"
    return f"{op}:{payload.get('page_id', '')}"


# ---------------------------------------------------------------------------
# Timer state machine (Phase 3-2) — 純関数群。すべて timers[page_id] のdictとnowを受け取り、
# dictをその場で書き換える。副作用(Notion/Slack)は一切持たないためテストしやすい。
# ---------------------------------------------------------------------------

def _timer_start(entry: Dict[str, Any], now: datetime) -> None:
    entry["state"] = "running"
    entry["current_start"] = now.isoformat()
    entry.setdefault("segments", [])
    entry.setdefault("break_secs", 0)
    entry["updated_at"] = now.isoformat()


def _timer_pause(entry: Dict[str, Any], now: datetime) -> None:
    current_start = entry.get("current_start")
    if current_start:
        entry.setdefault("segments", []).append({"start": current_start, "end": now.isoformat()})
    entry["state"] = "paused"
    entry["paused_at"] = now.isoformat()
    entry.pop("current_start", None)
    entry.pop("break_alerted", None)
    entry["updated_at"] = now.isoformat()


def _timer_resume(entry: Dict[str, Any], now: datetime) -> None:
    paused_at = entry.get("paused_at")
    if paused_at:
        elapsed = (now - datetime.fromisoformat(paused_at)).total_seconds()
        entry["break_secs"] = entry.get("break_secs", 0) + elapsed
    entry["state"] = "running"
    entry["current_start"] = now.isoformat()
    entry.pop("paused_at", None)
    entry.pop("break_alerted", None)
    entry["updated_at"] = now.isoformat()


def _settle_in_progress_break(entry: Dict[str, Any], now: datetime) -> None:
    """G-3: 休憩中(paused)のまま終了する場合、進行中の休憩をbreak_secsへ確定させる。

    `_timer_resume`はpaused_atからの経過をbreak_secsに積むが、完了/放置GCは
    paused_atをpopするだけで捨てていた。その結果「10:00着手→10:30休憩→11:00完了」で
    break_mins=0が`actual_source="timer"`の実測値としてNotionに書かれ、30分休んだのに
    「休憩ゼロ」と断定されていた(「不明な値を0と断定しない」という原則に反する)。"""
    paused_at = entry.get("paused_at")
    if not paused_at:
        return
    try:
        elapsed = (now - datetime.fromisoformat(paused_at)).total_seconds()
    except ValueError:
        return
    if elapsed > 0:
        entry["break_secs"] = entry.get("break_secs", 0) + elapsed


def _timer_complete(entry: Dict[str, Any], now: datetime) -> None:
    current_start = entry.get("current_start")
    if entry.get("state") == "running" and current_start:
        entry.setdefault("segments", []).append({"start": current_start, "end": now.isoformat()})
    _settle_in_progress_break(entry, now)
    entry["state"] = "done"
    entry.pop("current_start", None)
    entry.pop("paused_at", None)
    entry["updated_at"] = now.isoformat()


def _timer_abandon(entry: Dict[str, Any], now: datetime) -> None:
    """放置GC専用(C-2)。runningの進行中セグメントは記録せずに破棄する(=最後の操作時刻で確定した
    ことになり、放置していた時間を実績[Actual Mins]に加算しない)。過去に確定済みのsegmentsは
    保持したまま state のみ abandoned にする。

    G-3: 進行中の"作業"は破棄するが、進行中の"休憩"は確定させる。休憩中に放置された
    場合、その時間は実績(Actual Mins)には入らず休憩として記録されるのが正しい。"""
    _settle_in_progress_break(entry, now)
    entry["state"] = "abandoned"
    entry.pop("current_start", None)
    entry.pop("paused_at", None)
    entry.pop("break_alerted", None)
    entry["updated_at"] = now.isoformat()


def _timer_actual_mins(entry: Dict[str, Any]) -> int:
    total = 0.0
    for seg in entry.get("segments", []):
        start = datetime.fromisoformat(seg["start"])
        end = datetime.fromisoformat(seg["end"])
        total += (end - start).total_seconds()
    return round(total / 60)


def _timer_break_mins(entry: Dict[str, Any]) -> int:
    return round(entry.get("break_secs", 0) / 60)


def _timer_elapsed_seconds(entry: Dict[str, Any], now: datetime) -> float:
    """表示用: これまでの作業経過秒数(runningなら進行中セグメントも含める)。"""
    total = 0.0
    for seg in entry.get("segments", []):
        start = datetime.fromisoformat(seg["start"])
        end = datetime.fromisoformat(seg["end"])
        total += (end - start).total_seconds()
    if entry.get("state") == "running" and entry.get("current_start"):
        total += (now - datetime.fromisoformat(entry["current_start"])).total_seconds()
    return total


def _timer_current_break_seconds(entry: Dict[str, Any], now: datetime) -> float:
    """表示用: 休憩中の経過秒数(まだbreak_secsに加算されていない進行中分を含める)。"""
    total = entry.get("break_secs", 0)
    if entry.get("state") == "paused" and entry.get("paused_at"):
        total += (now - datetime.fromisoformat(entry["paused_at"])).total_seconds()
    return total


# ---------------------------------------------------------------------------
# Accuracy report (Phase 3-2)
# ---------------------------------------------------------------------------

def _format_accuracy_report(
    estimated_mins: int, actual_mins: int, break_mins: Optional[int], tolerance: float
) -> str:
    """判断2: break_minsは実測が無い(自己申告のみの)場合Noneを許容し、"0分"
    (=休憩しなかった、という誤った断定)ではなく「不明」と表示する。"""
    break_display = "不明" if break_mins is None else f"{break_mins}分"
    base = f"見積: {estimated_mins}分 / 実績: {actual_mins}分 / 休憩: {break_display}"
    if not estimated_mins:
        return f"✅ 完了を記録しました。\n{base}\n見積もりが未設定のため精度は評価できません。"
    diff_ratio = (actual_mins - estimated_mins) / estimated_mins
    if diff_ratio > tolerance:
        pct = round(diff_ratio * 100)
        verdict = f"▶ 見積超過 +{pct}%"
        detail = "見積もり精度に問題があります。次回同種のタスクでは実績値を基準に見積もること。"
    elif diff_ratio < -tolerance:
        pct = round(diff_ratio * 100)
        verdict = f"▶ 見積過大 {pct}%"
        detail = "見積もりが過大です。バッファの取りすぎを是正すること。"
    else:
        verdict = "▶ 許容範囲内"
        detail = "見積もり精度は許容範囲です。"
    return f"✅ 完了を記録しました。\n{base}  {verdict}\n{detail}"


# ---------------------------------------------------------------------------
# Block Kit text helpers
# ---------------------------------------------------------------------------

def _truncate(value: Optional[Any], limit: int) -> str:
    s = "" if value is None else str(value)
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Start-time scheduling helpers (Phase 3-1)
# ---------------------------------------------------------------------------

DEFAULT_ESTIMATED_MINS_FOR_COLLISION = 60


def _validate_start_datetime(start_dt: datetime, due_date_str: Optional[str], now: datetime) -> Optional[str]:
    """開始時刻の妥当性を検証する。問題があれば理由を返し、なければNone。

    Phase 1-A: 過去の開始時刻は却下しない(「すでに着手済み」として受理する側の
    分岐に回す。R-01/R-02/R-03の原因だったデッドロックを解消するため、ここでは
    締切超過のみを却下理由として扱う。過去/未来の判定は呼び出し側
    (`handle_start_time_reply`)が`start_dt <= now`を見て行うこと。"""
    if due_date_str:
        try:
            due = datetime.strptime(due_date_str, "%Y-%m-%d").date()
        except ValueError:
            due = None
        if due and start_dt.date() > due:
            return f"締切({due_date_str})を過ぎた時刻は指定できません。締切以内の時刻を指定し直してください。"
    return None


# ---------------------------------------------------------------------------
# Intent classification (Phase 1-A)
# ---------------------------------------------------------------------------
# 会話状態(awaiting_*等)より先に判定する。LLM呼び出しには依存しない
# (キーワードのみで判定するため、ネットワークなしでテストが通る。主要語のみを
# 対象にした軽量な分類であり、細かなニュアンスの判定はここでは行わない)。

INTENT_COMPLETE = "COMPLETE"
INTENT_PAUSE = "PAUSE"
INTENT_POSTPONE = "POSTPONE"
INTENT_CONSULT = "CONSULT"
INTENT_REPORT_ACTUAL = "REPORT_ACTUAL"
INTENT_CANCEL_INPUT = "CANCEL_INPUT"
INTENT_STATUS = "STATUS"
INTENT_OTHER = "OTHER"

_CANCEL_KEYWORDS = ("取消", "キャンセル", "やめる", "中止")
_COMPLETE_KEYWORDS = ("完了", "終わりました", "終わった", "できました", "済んだ", "済みました")
_REPORT_ACTUAL_KEYWORDS = ("実作業時間", "実績")
_POSTPONE_KEYWORDS = ("延期", "先延ばし", "遅らせ")
_CONSULT_KEYWORDS = ("相談", "ボトルネック", "詰まって", "止まって")
_PAUSE_KEYWORDS = ("休憩", "中断", "一時停止")
_STATUS_KEYWORDS = ("状況", "ステータス", "進捗")


def classify_intent(text: Optional[str]) -> str:
    """メッセージ本文からユーザーの意図を分類する(1-A)。優先度は
    CANCEL_INPUT > COMPLETE > REPORT_ACTUAL > POSTPONE > CONSULT > PAUSE >
    STATUS > OTHER。取消は常に最優先(あらゆるawaiting_*から抜け出せるように)、
    完了は実績報告より優先(「実作業時間80分で完了しました」のような文は完了として
    扱い、実績報告はCOMPLETE以外の完了語を含まない実績報告のみに絞る)。"""
    t = (text or "").strip()
    if not t:
        return INTENT_OTHER
    if any(kw in t for kw in _CANCEL_KEYWORDS):
        return INTENT_CANCEL_INPUT
    if any(kw in t for kw in _COMPLETE_KEYWORDS):
        return INTENT_COMPLETE
    if any(kw in t for kw in _REPORT_ACTUAL_KEYWORDS):
        return INTENT_REPORT_ACTUAL
    if any(kw in t for kw in _POSTPONE_KEYWORDS):
        return INTENT_POSTPONE
    if any(kw in t for kw in _CONSULT_KEYWORDS):
        return INTENT_CONSULT
    if any(kw in t for kw in _PAUSE_KEYWORDS):
        return INTENT_PAUSE
    if any(kw in t for kw in _STATUS_KEYWORDS):
        return INTENT_STATUS
    return INTENT_OTHER


# ---------------------------------------------------------------------------
# Elapsed-time display formatting (Phase 1-D)
# ---------------------------------------------------------------------------

def _format_elapsed_minutes(total_minutes: int) -> str:
    """経過分数を表示用文字列に変換する。60分未満は「M分」、60分以上は
    「H時間M分」(日跨ぎ・24時間超でも単純に時間を積み上げるだけでよい)。"""
    if total_minutes < 60:
        return f"{total_minutes}分"
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}時間{minutes}分"


# ---------------------------------------------------------------------------
# awaiting_* のタイムアウト判定(Phase 1-A)
# ---------------------------------------------------------------------------

AWAITING_INPUT_TIMEOUT_MINUTES = 30


def _is_awaiting_expired(expires_at: Optional[str], now: datetime) -> bool:
    """awaiting_*状態のexpires_at(ISO8601文字列)がnowを過ぎていればTrue。
    expires_atが無い/不正な場合は「無期限」として扱いFalseを返す(既存データとの
    後方互換のため。新規にawaiting_*へ入る経路は必ずexpires_atを設定すること)。"""
    if not expires_at:
        return False
    try:
        exp = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    return now >= exp


# ---------------------------------------------------------------------------
# 実績時間(分)の抽出(Phase 1-A: REPORT_ACTUAL)
# ---------------------------------------------------------------------------

_MINUTES_WITH_HOURS_RE = re.compile(r"(?:(\d+)\s*時間)?\s*(\d+)\s*分")
_HOURS_ONLY_RE = re.compile(r"(\d+)\s*時間")


def _extract_minutes(text: Optional[str]) -> Optional[int]:
    """『実作業時間80分』『実作業時間1時間20分』『2時間』のような文字列から
    分数を抽出する。抽出できなければNone。LLMには依存しない(正規表現のみ)。"""
    if not text:
        return None
    m = _MINUTES_WITH_HOURS_RE.search(text)
    if m:
        hours = int(m.group(1)) if m.group(1) else 0
        minutes = int(m.group(2))
        return hours * 60 + minutes
    m2 = _HOURS_ONLY_RE.search(text)
    if m2:
        return int(m2.group(1)) * 60
    return None


def _normalize_schedule_interval(
    raw_start: Optional[str], raw_mins: Any, task_name: Optional[str]
) -> Optional[Dict[str, Any]]:
    """(start, end, name)の正規化形式に変換する。開始時刻が無い/不正ならNone。
    見積が無い/不正なら DEFAULT_ESTIMATED_MINS_FOR_COLLISION を仮定する(過検知の方が安全)。"""
    if not raw_start:
        return None
    try:
        start = datetime.fromisoformat(raw_start)
    except ValueError:
        return None
    try:
        mins = int(raw_mins or 0) or DEFAULT_ESTIMATED_MINS_FOR_COLLISION
    except (TypeError, ValueError):
        mins = DEFAULT_ESTIMATED_MINS_FOR_COLLISION
    return {"start": start, "end": start + timedelta(minutes=mins), "task_name": task_name or "(無題タスク)"}


# ---------------------------------------------------------------------------
# Button state transition validation (Phase 1-5 / C-1 / C-2)
# ---------------------------------------------------------------------------

# ボタンごとに許可される「現在のNotionステータス」の集合。
# ここに列挙されないアクション(相談・延期)は Done 以外なら常に許可する。
# C-1: Blocked/Deferredは「未着手」として着手を許可する(復帰経路)。
# 恒久的な終端は Done からの遷移のみ — Done→*は_validate_transition側で無条件に拒否する。
ACTION_ALLOWED_CURRENT_STATUS = {
    "start_task": {STATUS_READY, STATUS_BLOCKED, STATUS_DEFERRED},
    # F-6: 以前は In Progress からしか完了できず、「着手を押していないタスクは
    # 永久に完了できない」状態だった(着手自体がWIP制限で塞がれていると詰む)。
    # Done以外のどの状態からも完了を許可する。計測データが無い完了は
    # agent.on_complete が完了報告モーダルで実績を回収し、Actual Source は
    # self_report として記録されるため、実測との区別は失われない。
    # Done からの遷移は_validate_transitionの先頭で別途禁止している(C-1)。
    "complete_task": {STATUS_IN_PROGRESS, STATUS_READY, STATUS_BLOCKED, STATUS_DEFERRED},
}

# ボタンごとに許可される「現在のタイマー状態」の集合(3-3)。complete_taskはここに含めない
# (タイマーが存在しない異常系でも、Notionステータスさえ In Progress なら完了を許可するため)。
# C-2: abandoned(放置GCで中断)からも着手を許可し、新規セグメントで再開できるようにする。
ACTION_ALLOWED_TIMER_STATES = {
    "start_task": {None, "abandoned"},
    "pause_task": {"running"},
    "resume_task": {"paused"},
}


def _validate_transition(action: str, current_status: str, timer_state: Optional[str]) -> Optional[str]:
    """許可されない状態遷移ならユーザーに返すエラーメッセージを返す。許可されるならNone。
    Doneのみが恒久的な終端であり、そこからの遷移は一切許可しない(C-1)。
    Blocked/DeferredはReady同様「未着手」として着手(start_task)のみ許可する。"""
    if current_status == STATUS_DONE or timer_state == "done":
        return "⚠️ このタスクは既に完了しています。完了後の操作は一切できません。"
    allowed_status = ACTION_ALLOWED_CURRENT_STATUS.get(action)
    if allowed_status is not None and current_status not in allowed_status:
        return f"⚠️ 現在のステータス「{current_status}」からはこの操作を実行できません。"
    allowed_timer = ACTION_ALLOWED_TIMER_STATES.get(action)
    if allowed_timer is not None and timer_state not in allowed_timer:
        return "⚠️ 現在の作業状態からはこの操作を実行できません。"
    return None


# ---------------------------------------------------------------------------
# Phase 2: 表示層の統一 — LLM自由文をSlack mrkdwnへ変換し、Block Kit経由に一本化する
# ---------------------------------------------------------------------------
# LLMは`with_structured_output`によりJSONスキーマ(TaskExtraction等)には既に従うが、
# スキーマ内の自由記述フィールド(pm_response等)がGitHub風Markdown(`**太字**`や
# `|表|`)を書いてしまうことがある。Slackの`mrkdwn`はGitHub Markdownと互換が無い
# (`**x**`はそのまま表示され、パイプ区切り表は一切解釈されない)ため、Slackへ送る
# 直前にこの関数を必ず経由させる(変換ロジックを1箇所に集約)。

_BOLD_MD_RE = re.compile(r"\*\*(.+?)\*\*")
# G-13: `\s*` は改行も食うため、`#` だけの行が次の行を吸収して1行消えていた。
# また `#4 の件` のようなissue番号参照まで見出しと誤認していた。
# `#` の後に「改行以外の空白」を1つ以上必須にし、行内で完結させる。
_HEADER_MD_RE = re.compile(r"^#{1,6}[^\S\n]+(\S[^\n]*)$", re.MULTILINE)
# G-13: `[text](url)` → `<url|text>`。Slackはmarkdownのリンク記法を解釈しない。
_LINK_MD_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
# G-13: ```で囲まれた領域を捕獲付きで分割する(splitの奇数番目がフェンス本体)。
_CODE_FENCE_SPLIT_RE = re.compile(r"(```.*?```)", re.S)
# Slackのcontextブロック要素の文字数上限(G-14)。超えるとinvalid_blocksになる。
SLACK_CONTEXT_TEXT_MAX_CHARS = 3000
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")


def _markdown_table_to_bullets(line_group: List[str]) -> List[str]:
    """Markdownテーブルの行群(ヘッダ行+区切り行+データ行)を、Slack mrkdwnで安全に
    表示できる箇条書きに変換する。ヘッダが無い/壊れている場合は`col1: col2: ...`の
    形でそのまま列挙する(情報を失わないことを優先し、体裁の完璧さは狙わない)。"""
    rows = [
        [cell.strip() for cell in row.split("|")]
        for row in line_group
        if not _TABLE_SEPARATOR_RE.match(row)
    ]
    if not rows:
        return []
    header = rows[0]
    bullets = []
    for row in rows[1:]:
        pairs = [f"{h}: {v}" for h, v in zip(header, row) if v]
        bullets.append(f"• {' / '.join(pairs)}" if pairs else f"• {' / '.join(row)}")
    if not bullets:
        # ヘッダ行しか無かった(データ行が無い)場合は、ヘッダ自体を1件として出す。
        bullets.append(f"• {' / '.join(c for c in header if c)}")
    return bullets


def _convert_mrkdwn_segment(segment: str) -> str:
    """コードフェンスの外側だけに適用する変換(G-13)。"""
    lines = segment.split("\n")
    out: List[str] = []
    i = 0
    while i < len(lines):
        if _TABLE_ROW_RE.match(lines[i]):
            group = []
            while i < len(lines) and (_TABLE_ROW_RE.match(lines[i]) or _TABLE_SEPARATOR_RE.match(lines[i])):
                group.append(lines[i])
                i += 1
            out.extend(_markdown_table_to_bullets(group))
            continue
        out.append(lines[i])
        i += 1
    converted = "\n".join(out)
    converted = _HEADER_MD_RE.sub(lambda m: f"*{m.group(1).strip()}*", converted)
    converted = _BOLD_MD_RE.sub(lambda m: f"*{m.group(1)}*", converted)
    converted = _LINK_MD_RE.sub(lambda m: f"<{m.group(2)}|{m.group(1)}>", converted)
    return converted


def to_slack_mrkdwn(text: Optional[str]) -> str:
    """LLM自由文をSlack mrkdwnへ変換する(Phase 2項目1/3)。
    - `**太字**` → `*太字*`(SlackはGitHub風の二重アスタリスクを解釈しない)
    - `# 見出し` → `*見出し*`(Slackにmrkdwnの見出し記法は無い)
    - Markdownテーブル(`| a | b |` + `|---|---|`) → 箇条書き(Slackはテーブルを
      一切解釈しないため、パイプ区切りの生文字列がそのまま表示されてしまうのを防ぐ)
    - `[text](url)` → `<url|text>`(Slackのリンク記法)

    G-13: コードフェンス(```)の内側は一切変換しない。従来は内側まで変換され、
    `# deploy to prod` のようなコメント行が `*deploy to prod*` に化けて、
    ユーザーがコピペするコマンドにアスタリスクが混入していた。
    """
    if not text:
        return text or ""
    # フェンス行で分割し、偶数番目(フェンス外)だけ変換する。
    parts = _CODE_FENCE_SPLIT_RE.split(text)
    return "".join(
        part if index % 2 == 1 else _convert_mrkdwn_segment(part)
        for index, part in enumerate(parts)
    )


_COUNT_PHRASE_RE = re.compile(r"以下(\d+)点")

# 本文中で実際に列挙されている項目の見出し。①②③ / 1. / 1) / (1) の4系統を拾う。
_ENUM_ITEM_RE = re.compile(r"^\s*(?:[①-⑳]|\(\d+\)|\d+[.)])\s*\S")


def count_enumerated_items(text: str) -> int:
    """本文中で実際に列挙されている項目数を数える。
    F-4: 実機で「以下3点を即時回答してください」と書きながら本文には①②の2点しか
    列挙されていない不一致が出た。原因は件数の根拠を missing_or_vague_fields
    (LLMの申告値)に置いていたことで、本文の列挙とは別物だったため。
    表示上の整合はあくまで本文の列挙数を正とする。"""
    return sum(1 for line in text.split("\n") if _ENUM_ITEM_RE.match(line))


def correct_count_phrase(text: str, actual_count: int) -> str:
    """Phase 2項目5: 本文中の「以下N点」等の件数表現を、実際のリスト長に機械的に
    合わせる(LLMに数えさせない。「以下2点」と言いながら実際は3点、という不一致の
    再発防止)。該当箇所が無ければ何もしない。

    F-4: 本文に列挙(①②③ / 1. 等)がある場合は、その実数を最優先で採用する。
    列挙が無い場合のみ、呼び出し元が渡す actual_count にフォールバックする。"""
    if not _COUNT_PHRASE_RE.search(text):
        return text
    enumerated = count_enumerated_items(text)
    count = enumerated if enumerated > 0 else actual_count
    return _COUNT_PHRASE_RE.sub(f"以下{count}点", text)


def _fence_safe_split_index(lines: List[str], max_lines: int) -> int:
    """G-14: コードフェンスの途中で切らない分割位置を返す。

    従来は無条件に max_lines 行で切っていたため、3行目でフェンスが開く応答では
    body側に閉じない ``` が残り、detail側は開始記号を失った本文になっていた。
    max_lines時点でフェンスが開いていれば、その閉じ位置まで body に含める。"""
    open_fence = False
    for index in range(min(max_lines, len(lines))):
        if lines[index].lstrip().startswith("```"):
            open_fence = not open_fence
    if not open_fence:
        return max_lines
    for index in range(max_lines, len(lines)):
        if lines[index].lstrip().startswith("```"):
            return index + 1  # 閉じ行まで含める
    return len(lines)  # 閉じが無い(壊れた入力)。分割せず全部bodyにする


def split_body_and_detail(text: str, max_lines: int = 3) -> "tuple[str, Optional[str]]":
    """Phase 2項目6: 本文を先頭max_lines行までと、それ以降(詳細)に分割する。
    詳細部分がなければ(None, ...)ではなく2要素目がNoneのタプルを返す。
    空行のみの分割はしない(意味のある行だけを数える)。

    G-14: コードフェンスの途中では切らない。また detail は Slack の context ブロック
    要素上限(3000字)に収める — 超えると chat_postMessage が invalid_blocks を返し、
    ユーザーには何も表示されない(サイレント無反応)。"""
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text, None
    cut = _fence_safe_split_index(lines, max_lines)
    if cut >= len(lines):
        return text, None
    body = "\n".join(lines[:cut]).rstrip()
    detail = "\n".join(lines[cut:]).strip()
    if len(detail) > SLACK_CONTEXT_TEXT_MAX_CHARS:
        ellipsis = "…(以下省略)"
        detail = detail[: SLACK_CONTEXT_TEXT_MAX_CHARS - len(ellipsis)] + ellipsis
    return body, (detail or None)


# ---------------------------------------------------------------------------
# Phase 3項目1/5: `/task` モーダルの入力解析と検証
# ---------------------------------------------------------------------------
# Slackのview_submissionペイロード(view.state.values)からフィールドを取り出し、
# 優先度別の必須項目(required_fields_for_priority)に照らして検証する。
# Slack SDKにもNotionにも依存しない純関数として書き、モーダル無しでテストできる
# ようにする。稼働開始はdatepicker+timepickerで受け取るため、テキストの日時
# パースを一切経由しない(実機で「今日(YYYY-MM-DD)何時から?」と決め打ちして
# 日跨ぎを指定できなかった問題の解消 — Phase 3項目5)。

MODAL_BLOCK_TASK_NAME = "task_name"
MODAL_BLOCK_DUE_DATE = "due_date"
MODAL_BLOCK_PRIORITY = "priority"
MODAL_BLOCK_ESTIMATED_MINS = "estimated_mins"
MODAL_BLOCK_MICRO_ACTION = "micro_action"
MODAL_BLOCK_START_DATE = "start_date"
MODAL_BLOCK_START_TIME = "start_time"
MODAL_ACTION_ID = "value"


def _modal_field(values: Dict[str, Any], block_id: str) -> Dict[str, Any]:
    return (values.get(block_id) or {}).get(MODAL_ACTION_ID) or {}


def parse_task_modal_values(values: Dict[str, Any]) -> Dict[str, Any]:
    """view.state.valuesから各フィールドの生の値を取り出す(検証はしない)。
    未入力(optionalブロック)はNoneになる。"""

    def _text(block_id: str) -> Optional[str]:
        raw = _modal_field(values, block_id).get("value")
        if raw is None:
            return None
        stripped = raw.strip()
        return stripped or None

    def _selected(block_id: str) -> Optional[str]:
        option = _modal_field(values, block_id).get("selected_option")
        return option.get("value") if option else None

    return {
        "task_name": _text(MODAL_BLOCK_TASK_NAME),
        "due_date": _modal_field(values, MODAL_BLOCK_DUE_DATE).get("selected_date"),
        "priority": _selected(MODAL_BLOCK_PRIORITY),
        "estimated_mins": _text(MODAL_BLOCK_ESTIMATED_MINS),
        "micro_action": _text(MODAL_BLOCK_MICRO_ACTION),
        "start_date": _modal_field(values, MODAL_BLOCK_START_DATE).get("selected_date"),
        "start_time": _modal_field(values, MODAL_BLOCK_START_TIME).get("selected_time"),
    }


def validate_task_modal_fields(fields: Dict[str, Any]) -> Dict[str, str]:
    """優先度別の必須項目に照らして検証し、`{block_id: エラーメッセージ}`を返す
    (Slackの`ack(response_action="errors", errors=...)`にそのまま渡せる形)。
    問題が無ければ空dict。"""
    errors: Dict[str, str] = {}
    priority = fields.get("priority")
    required = required_fields_for_priority(priority)

    if not fields.get("task_name"):
        errors[MODAL_BLOCK_TASK_NAME] = "タスク名は必須です。完了の定義が一意に判定できる粒度で書いてください。"
    if not fields.get("due_date"):
        errors[MODAL_BLOCK_DUE_DATE] = "締切日は必須です。"
    if not priority:
        errors[MODAL_BLOCK_PRIORITY] = "優先度は必須です。"

    raw_mins = fields.get("estimated_mins")
    if "estimated_mins" in required:
        if raw_mins is None:
            errors[MODAL_BLOCK_ESTIMATED_MINS] = "見積もり時間は必須です(優先度によらず必要)。"
        else:
            try:
                mins = int(str(raw_mins).strip())
            except (TypeError, ValueError):
                errors[MODAL_BLOCK_ESTIMATED_MINS] = "見積もり時間は分単位の整数で入力してください。"
            else:
                if mins <= 0:
                    errors[MODAL_BLOCK_ESTIMATED_MINS] = "見積もり時間は1分以上で入力してください。"
                elif mins > MAX_ESTIMATED_MINS:
                    errors[MODAL_BLOCK_ESTIMATED_MINS] = (
                        f"見積もり時間が大きすぎます({MAX_ESTIMATED_MINS}分=30日まで)。"
                        "この粒度のタスクは分解してください。"
                    )

    if "micro_action" in required and not fields.get("micro_action"):
        errors[MODAL_BLOCK_MICRO_ACTION] = "P0タスクでは5分着手アクションが必須です。"

    start_date = fields.get("start_date")
    start_time = fields.get("start_time")
    if "scheduled_start" in required:
        if not start_date:
            errors[MODAL_BLOCK_START_DATE] = "この優先度では稼働開始日が必須です。"
        if not start_time:
            errors[MODAL_BLOCK_START_TIME] = "この優先度では稼働開始時刻が必須です。"
    else:
        # P2は任意。ただし日付・時刻の片方だけの指定は不完全なので却下する。
        if start_date and not start_time:
            errors[MODAL_BLOCK_START_TIME] = "稼働開始日を指定した場合は時刻も指定してください。"
        if start_time and not start_date:
            errors[MODAL_BLOCK_START_DATE] = "稼働開始時刻を指定した場合は日付も指定してください。"

    return errors


# G-15: 分数の上限。従来は `<= 0` しか弾いておらず、巨大な値が検証を通過して
# `now - timedelta(minutes=...)` が OverflowError になり、ack済みのview submission
# ハンドラ内で落ちてモーダルは正常に閉じ、タスクは完了せずエラーも出ない、という
# サイレント失敗になっていた。現実的な上限で弾いてモーダル内エラーとして返す。
MAX_ACTUAL_MINS = 24 * 60          # 1回の作業実績は24時間まで
MAX_BREAK_MINS = 24 * 60           # 休憩も24時間まで
MAX_ESTIMATED_MINS = 30 * 24 * 60  # 見積もりは30日まで(それ以上は分解すべき粒度)

MODAL_BLOCK_ACTUAL_MINS = "actual_mins"
MODAL_BLOCK_BREAK_MINS = "break_mins"


def parse_completion_modal_values(values: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """完了報告モーダル(Phase 3項目4)の入力を取り出す。"""

    def _text(block_id: str) -> Optional[str]:
        raw = _modal_field(values, block_id).get("value")
        if raw is None:
            return None
        stripped = raw.strip()
        return stripped or None

    return {
        "actual_mins": _text(MODAL_BLOCK_ACTUAL_MINS),
        "break_mins": _text(MODAL_BLOCK_BREAK_MINS),
    }


def validate_completion_modal_fields(fields: Dict[str, Any]) -> Dict[str, str]:
    """完了報告モーダルの検証。実作業時間は必須、休憩時間は任意
    (未入力ならNone=不明として扱う。0分と混同しない — Phase 2判断2)。"""
    errors: Dict[str, str] = {}

    raw_actual = fields.get("actual_mins")
    if raw_actual is None:
        errors[MODAL_BLOCK_ACTUAL_MINS] = "実作業時間は必須です。"
    else:
        try:
            actual = int(str(raw_actual).strip())
        except (TypeError, ValueError):
            errors[MODAL_BLOCK_ACTUAL_MINS] = "実作業時間は分単位の整数で入力してください。"
        else:
            if actual <= 0:
                errors[MODAL_BLOCK_ACTUAL_MINS] = "実作業時間は1分以上で入力してください。"
            elif actual > MAX_ACTUAL_MINS:
                errors[MODAL_BLOCK_ACTUAL_MINS] = (
                    f"実作業時間が大きすぎます({MAX_ACTUAL_MINS}分=24時間まで)。"
                    "長時間のタスクは分割して記録してください。"
                )

    raw_break = fields.get("break_mins")
    if raw_break is not None:
        try:
            brk = int(str(raw_break).strip())
        except (TypeError, ValueError):
            errors[MODAL_BLOCK_BREAK_MINS] = "休憩時間は分単位の整数で入力してください。"
        else:
            if brk < 0:
                errors[MODAL_BLOCK_BREAK_MINS] = "休憩時間は0分以上で入力してください。"
            elif brk > MAX_BREAK_MINS:
                errors[MODAL_BLOCK_BREAK_MINS] = f"休憩時間が大きすぎます({MAX_BREAK_MINS}分=24時間まで)。"

    return errors


def build_scheduled_start_iso(start_date: Optional[str], start_time: Optional[str], tzinfo) -> Optional[str]:
    """datepicker(YYYY-MM-DD)とtimepicker(HH:MM)からISO8601(タイムゾーン付き)を
    組み立てる。どちらか欠けていればNone。テキストの日時パースを経由しないため、
    日跨ぎの指定も素直に表現できる。"""
    if not start_date or not start_time:
        return None
    try:
        naive = datetime.strptime(f"{start_date} {start_time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return naive.replace(tzinfo=tzinfo).isoformat()
