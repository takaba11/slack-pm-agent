"""G-7: 同じキーへの再キューが in-flight の書き込みとレースし、新しい内容が消える。

`_flush_pending_writes` はスナップショットを取り、ロック外で Notion I/O を行い、
その後 `write_id` で pop する。一方 `_enqueue_pending_write` は同じキーへ無条件で
上書きするため:

再現A: 締切を 09-01 に延期 → キュー → フラッシュがNotion呼び出し中 →
       ユーザーが 09-10 に再延期 → これも失敗して同じキーで再キュー →
       in-flightの09-01が成功 → フラッシュがそのキーをpopし、09-10のエントリを削除。
       Notionは誤った日付で確定し、ユーザーには「保持して再試行します」と伝えたまま
       実行されない。
再現B: append_pm_feedback は本来 append セマンティクスなのに page_id で dedupe され、
       相談フィードバックと延期承認フィードバックが1件に潰れて片方が永久に失われる。
併せて: 再キュー時に attempts が 1 にリセットされ、created_page_id
       (二段階コミットのチェックポイント)も失われる。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import agent
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _err():
    return agent.NotionTaskError("一時障害", code="service_unavailable")


def _client(mocker):
    c = mocker.MagicMock()
    c.chat_postMessage.return_value = {"ts": "1.1"}
    return c


# ---------------------------------------------------------------------------
# 再現A: in-flight の完了が、後から積まれた新しい内容を消す
# ---------------------------------------------------------------------------

def test_flush_does_not_delete_a_newer_requeued_entry(mocker):
    """フラッシュ中に同じキーへ新しい内容が再キューされたら、それを消してはいけない。"""
    write_id = agent._enqueue_pending_write(
        "update_due_date", {"page_id": "p1", "due_date": "2026-09-01"}, "C1", "1.1", _err()
    )
    # next_retry_at を過去にして即フラッシュ対象にする
    agent.STATE["pending_writes"][write_id]["next_retry_at"] = (
        datetime.now(TZ) - timedelta(minutes=1)
    ).isoformat()

    def _slow_update(page_id, due_date):
        # Notion I/O 中にユーザーが再延期し、同じキーへ新しい内容が積まれる
        agent._enqueue_pending_write(
            "update_due_date", {"page_id": "p1", "due_date": "2026-09-10"}, "C1", "1.1", _err()
        )
        return None

    mocker.patch.object(agent.notion, "update_due_date", side_effect=_slow_update)

    agent._flush_pending_writes(_client(mocker))

    remaining = agent.STATE.get("pending_writes", {}).get(write_id)
    assert remaining is not None, "後から積まれた新しい内容(09-10)が消えている"
    assert remaining["payload"]["due_date"] == "2026-09-10"


# ---------------------------------------------------------------------------
# 再現B: append セマンティクスの op が dedupe で潰れる
# ---------------------------------------------------------------------------

def test_append_pm_feedback_entries_are_not_deduped_into_one():
    """相談フィードバックと延期承認フィードバックは別々に保持されなければならない。"""
    agent._enqueue_pending_write(
        "append_pm_feedback", {"page_id": "p1", "text": "[ボトルネック] 詰まっています"}, "C1", "1.1", _err()
    )
    agent._enqueue_pending_write(
        "append_pm_feedback", {"page_id": "p1", "text": "[延期承認] 新締切 2026-09-10"}, "C1", "1.1", _err()
    )

    pending = agent.STATE.get("pending_writes", {})
    texts = {e["payload"]["text"] for e in pending.values() if e["op"] == "append_pm_feedback"}
    assert len(texts) == 2, f"appendが1件に潰れて片方が失われている: {texts}"


def test_identical_append_is_still_deduped():
    """全く同じ内容の再キューは重複させない(無限増殖の防止)。"""
    for _ in range(3):
        agent._enqueue_pending_write(
            "append_pm_feedback", {"page_id": "p1", "text": "同じ内容"}, "C1", "1.1", _err()
        )

    appends = [e for e in agent.STATE.get("pending_writes", {}).values() if e["op"] == "append_pm_feedback"]
    assert len(appends) == 1


def test_status_update_is_still_deduped_to_the_latest_value():
    """append以外は従来どおり最新の値だけを残す(既存の重複排除は維持)。"""
    agent._enqueue_pending_write("update_status", {"page_id": "p1", "status": agent.STATUS_READY}, "C1", "1.1", _err())
    agent._enqueue_pending_write("update_status", {"page_id": "p1", "status": agent.STATUS_DONE}, "C1", "1.1", _err())

    entries = [e for e in agent.STATE.get("pending_writes", {}).values() if e["op"] == "update_status"]
    assert len(entries) == 1
    assert entries[0]["payload"]["status"] == agent.STATUS_DONE


# ---------------------------------------------------------------------------
# 再キュー時に attempts / created_page_id を引き継ぐ
# ---------------------------------------------------------------------------

def test_requeue_carries_over_attempts():
    """attemptsが毎回1にリセットされると、リトライ上限に永久に到達しない。"""
    write_id = agent._enqueue_pending_write(
        "update_status", {"page_id": "p1", "status": agent.STATUS_DONE}, "C1", "1.1", _err()
    )
    agent.STATE["pending_writes"][write_id]["attempts"] = 3

    agent._enqueue_pending_write(
        "update_status", {"page_id": "p1", "status": agent.STATUS_DONE}, "C1", "1.1", _err()
    )

    assert agent.STATE["pending_writes"][write_id]["attempts"] >= 3, "attemptsがリセットされている"


def test_requeue_preserves_created_page_id_checkpoint():
    """二段階コミットのチェックポイントが失われると、同じタスクが二重登録される。"""
    write_id = agent._enqueue_pending_write(
        "create_task",
        {"task_name": "t", "due_date": "2026-09-30", "priority": pure.PRIORITY_P1,
         "estimated_mins": 30, "micro_action": "x"},
        "C1", "1.1", _err(),
    )
    agent.STATE["pending_writes"][write_id]["created_page_id"] = "already-created"

    agent._enqueue_pending_write(
        "create_task",
        {"task_name": "t", "due_date": "2026-09-30", "priority": pure.PRIORITY_P1,
         "estimated_mins": 30, "micro_action": "x"},
        "C1", "1.1", _err(),
    )

    assert agent.STATE["pending_writes"][write_id].get("created_page_id") == "already-created", (
        "created_page_idチェックポイントが失われている(二重登録の原因になる)"
    )
