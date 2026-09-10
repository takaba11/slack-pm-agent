"""Phase 3(claude_code_prompt.md): 入力体験の改善。

状態機械・意図分類の優先順位・Notion書き込み順序(Phase 1で確定済み)、および
表示層の設計(Phase 2で確定済み)には手を入れていない。"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import agent
import notion_task_client as ntc
import pure

TZ = ZoneInfo("Asia/Tokyo")


def _client_stub(mocker):
    client = mocker.MagicMock()
    client.auth_test.return_value = {"user_id": "UBOT"}
    client.conversations_replies.return_value = {"messages": [], "has_more": False}
    client.chat_postMessage.return_value = {"ts": "9.9"}
    return client


def _modal_values(
    *, task_name="講師リスト100件をExcelに作成し完了させる", due_date="2026-09-01",
    priority=pure.PRIORITY_P0, estimated_mins="30", micro_action="Excelを開き見出しを入力する",
    start_date=None, start_time=None,
):
    def _wrap(payload):
        return {agent.MODAL_ACTION_ID: payload}

    values = {
        agent.MODAL_BLOCK_TASK_NAME: _wrap({"value": task_name}),
        agent.MODAL_BLOCK_DUE_DATE: _wrap({"selected_date": due_date}),
        agent.MODAL_BLOCK_PRIORITY: _wrap(
            {"selected_option": {"value": priority}} if priority else {"selected_option": None}
        ),
        agent.MODAL_BLOCK_ESTIMATED_MINS: _wrap({"value": estimated_mins}),
        agent.MODAL_BLOCK_MICRO_ACTION: _wrap({"value": micro_action}),
        agent.MODAL_BLOCK_START_DATE: _wrap({"selected_date": start_date}),
        agent.MODAL_BLOCK_START_TIME: _wrap({"selected_time": start_time}),
    }
    return values


def _submit_body(values, *, private_metadata=""):
    return {
        "user": {"id": "U1"},
        "view": {"state": {"values": values}, "private_metadata": private_metadata},
    }


# ---------------------------------------------------------------------------
# 項目3: 優先度別の必須項目
#
# | 優先度 | 必須項目 |
# |---|---|
# | P0 | タスク名・締切・見積・5分着手アクション・稼働開始 |
# | P1 | タスク名・締切・見積・稼働開始 |
# | P2 | タスク名・締切・見積 |
#
# 見積もりは優先度によらず必須(見積もりを出す行為自体がタスクを具体化させる。
# 空だとNotionのTime Ratioが計算できず見積補正で使えない行になる)。
# 実機で過剰だったのは「5分着手アクション」への詰めであり、そこをP0限定にする。
# ---------------------------------------------------------------------------

def test_estimated_mins_is_required_for_every_priority():
    """見積もりは優先度によらず必須。"""
    for priority in (pure.PRIORITY_P0, pure.PRIORITY_P1, pure.PRIORITY_P2, None):
        assert "estimated_mins" in pure.required_fields_for_priority(priority), priority


def test_micro_action_required_only_for_p0():
    assert "micro_action" in pure.required_fields_for_priority(pure.PRIORITY_P0)
    assert "micro_action" not in pure.required_fields_for_priority(pure.PRIORITY_P1)
    assert "micro_action" not in pure.required_fields_for_priority(pure.PRIORITY_P2)


def test_scheduled_start_required_for_p0_and_p1_but_not_p2():
    assert pure.requires_scheduled_start(pure.PRIORITY_P0) is True
    assert pure.requires_scheduled_start(pure.PRIORITY_P1) is True
    assert pure.requires_scheduled_start(pure.PRIORITY_P2) is False


def test_required_fields_exact_sets_match_specification():
    assert pure.required_fields_for_priority(pure.PRIORITY_P0) == frozenset(
        {"task_name", "due_date", "priority", "estimated_mins", "micro_action", "scheduled_start"}
    )
    assert pure.required_fields_for_priority(pure.PRIORITY_P1) == frozenset(
        {"task_name", "due_date", "priority", "estimated_mins", "scheduled_start"}
    )
    assert pure.required_fields_for_priority(pure.PRIORITY_P2) == frozenset(
        {"task_name", "due_date", "priority", "estimated_mins"}
    )


def test_required_fields_for_priority_unknown_priority_falls_back_to_p0():
    """priorityがまだ未確定(None)の間は、最も厳格な要件にフォールバックする。"""
    assert pure.required_fields_for_priority(None) == pure.REQUIRED_FIELDS_P0


def test_required_extraction_fields_excludes_scheduled_start():
    """TaskExtractionのバリデータが使う集合には、別フェーズで扱うscheduled_startを
    含めない。"""
    for priority in (pure.PRIORITY_P0, pure.PRIORITY_P1, pure.PRIORITY_P2, None):
        assert "scheduled_start" not in pure.required_extraction_fields_for_priority(priority)


@pytest.mark.parametrize(
    "priority,extra_fields,should_raise",
    [
        (pure.PRIORITY_P0, {}, True),  # micro_action/estimated_mins無しでP0はNG
        (pure.PRIORITY_P0, {"estimated_mins": 30}, True),  # micro_action無しでP0はNG
        (pure.PRIORITY_P0, {"micro_action": "x", "estimated_mins": 30}, False),
        (pure.PRIORITY_P1, {}, True),  # estimated_mins無しでP1はNG
        (pure.PRIORITY_P1, {"estimated_mins": 30}, False),  # micro_actionは不要
        (pure.PRIORITY_P2, {}, True),  # estimated_mins無しならP2でもNG(見積は常に必須)
        (pure.PRIORITY_P2, {"estimated_mins": 15}, False),
    ],
)
def test_task_extraction_validator_enforces_priority_specific_requirements(priority, extra_fields, should_raise):
    kwargs = dict(
        is_ready=True,
        task_name="t",
        due_date="2026-09-01",
        priority=priority,
        pm_response="ok",
    )
    kwargs.update(extra_fields)
    if should_raise:
        with pytest.raises(Exception):
            agent.TaskExtraction(**kwargs)
    else:
        agent.TaskExtraction(**kwargs)  # 例外が出ないこと自体がアサーション


def test_create_task_tolerates_none_estimated_mins_defensively(mocker):
    """通常フローでは到達しないが、estimated_mins=Noneでも例外にせず作成する
    (防御的許容)。Estimated Minsプロパティ自体は書き込まない。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._use_data_source_api = False  # parent構築時のdata_source_id解決(実通信)を回避
    client._schema_properties = lambda: {
        "Task Name": {}, "Status": {}, "Priority": {}, "Due Date": {}, "Micro Action": {},
        "Estimated Mins": {},
    }
    # G-4での意図変更: create_taskは非冪等なため`_call_with_retry`ではなく
    # `_call_no_retry`を経由するようになった(502等でリトライすると孤児ページが
    # 最大4個できるため)。このテストの主旨(estimated_mins=Noneでも例外にせず、
    # Estimated Minsプロパティを書き込まない)は変えず、スタブ先だけ追随させる。
    client._call_no_retry = mocker.MagicMock(return_value={"id": "new-page"})

    page_id = client.create_task(
        task_name="雑務", due_date="2026-09-01", priority=pure.PRIORITY_P2,
        estimated_mins=None, micro_action=None,
    )

    assert page_id == "new-page"
    _, kwargs = client._call_no_retry.call_args
    assert "Estimated Mins" not in kwargs["properties"]


def test_create_task_still_rejects_non_numeric_estimated_mins():
    """数値として解釈できない値は従来通り拒否される(後方互換)。"""
    client = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    client._schema_properties = lambda: {
        "Task Name": {}, "Status": {}, "Priority": {}, "Due Date": {}, "Estimated Mins": {}, "Micro Action": {},
    }
    with pytest.raises(ntc.NotionTaskError):
        client.create_task(
            task_name="t", due_date="2026-09-01", priority=pure.PRIORITY_P0,
            estimated_mins="not-a-number", micro_action="x",
        )
