"""Phase 2: 表示層の統一(claude_code_prompt.md Phase 2)の受入基準テスト。

スコープ: LLMが生成する自由文(pm_response/advice.content等)がSlackへ渡る経路のみを
対象にする。状態機械・意図分類の優先順位・Notion書き込み順序(Phase 1で確定済み)には
一切手を入れていない。固定文言(コード側で書いた定型メッセージ)はMarkdown崩れの
リスクが無い(LLMを経由しないため)ことをソース走査で確認するに留め、Block Kit化は
していない(全43箇所の機械変換はリスク対効果が見合わないと判断し、対象外とした
判断はPhase 2完了報告で明示する)。"""
import re
from pathlib import Path

import agent
import pure

AGENT_SRC = Path(agent.__file__).read_text(encoding="utf-8")


def _due_date_days_ahead(days: int) -> str:
    """G-17と同種の時限爆弾を避けるため、締切は実行時刻から算出する。
    固定日付にすると、テストが `now + N時間` で作る開始時刻がその日付を追い越した
    瞬間に `_validate_start_datetime` の締切超過判定で弾かれるようになる。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    return (datetime.now(ZoneInfo("Asia/Tokyo")) + timedelta(days=days)).strftime("%Y-%m-%d")


def _client_stub(mocker):
    client = mocker.MagicMock()
    client.auth_test.return_value = {"user_id": "UBOT"}
    client.conversations_replies.return_value = {"messages": [], "has_more": False}
    client.chat_postMessage.return_value = {"ts": "9.9"}
    return client


# ---------------------------------------------------------------------------
# 項目1/3: Markdown(太字/表)がSlackへ生で渡らない
# ---------------------------------------------------------------------------

def test_to_slack_mrkdwn_converts_bold_and_tables():
    raw = "**確定**\n\n| 項目 | 内容 |\n|---|---|\n| タスク名 | 資料作成 |\n"
    converted = pure.to_slack_mrkdwn(raw)
    assert "**" not in converted
    assert "|" not in converted
    assert "*確定*" in converted
    assert "タスク名" in converted and "資料作成" in converted


def test_task_collection_llm_bold_never_reaches_slack(mocker):
    """result.pm_responseに**太字**が含まれても、実際にchat_postMessageへ渡る
    text/blocksには**が残らない。"""
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "4001.001"
    key = agent._key(channel, thread_ts)
    client = _client_stub(mocker)
    result = agent.TaskExtraction(
        is_ready=False,
        missing_or_vague_fields=["priority", "due_date"],
        pm_response="**優先度**と**締切**が未確定です。",
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=result)

    event = {
        "client_msg_id": "ev-4001", "channel": channel, "ts": "4001.002",
        "thread_ts": thread_ts, "user": "U1", "text": "資料を作る",
    }
    agent.on_message(event, client)

    call = client.chat_postMessage.call_args
    assert "**" not in call.kwargs["text"]
    assert call.kwargs.get("blocks"), "LLM自由文の投稿がBlock Kit経由になっていない"
    assert "**" not in str(call.kwargs["blocks"])


def test_bottleneck_advice_markdown_table_never_reaches_slack(mocker):
    channel, thread_ts, page_id = "C1", "1.1", "page-bn"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {"stage": "awaiting_bottleneck", "page_id": page_id}
    mocker.patch.object(agent.notion, "update_bottleneck", return_value=None)
    mocker.patch.object(agent.notion, "append_pm_feedback", return_value=None)
    fake_advice = mocker.MagicMock(content="| 状況 | 対応 |\n|---|---|\n| 詰まり | 分解する |")
    mocker.patch.object(agent, "llm", mocker.MagicMock(invoke=mocker.MagicMock(return_value=fake_advice)))
    client = mocker.MagicMock()

    agent.handle_bottleneck_reply(client, channel, thread_ts, key, "詰まっています")

    call = client.chat_postMessage.call_args
    assert "|" not in call.kwargs["text"]
    assert call.kwargs.get("blocks")


# ---------------------------------------------------------------------------
# 項目5: 件数はLLMに数えさせず、リスト長から機械的に補正する
# ---------------------------------------------------------------------------

def test_missing_field_count_is_corrected_to_actual_list_length(mocker):
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "4002.001"
    client = _client_stub(mocker)
    result = agent.TaskExtraction(
        is_ready=False,
        missing_or_vague_fields=["priority", "due_date", "micro_action"],  # 実際は3点
        pm_response="以下2点を今すぐ回答してください。",  # LLMは2点と誤って主張
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=result)

    event = {
        "client_msg_id": "ev-4002", "channel": channel, "ts": "4002.002",
        "thread_ts": thread_ts, "user": "U1", "text": "資料を作る",
    }
    agent.on_message(event, client)

    posted_text = client.chat_postMessage.call_args.kwargs["text"]
    assert "以下3点" in posted_text
    assert "以下2点" not in posted_text


def test_correct_count_phrase_noop_when_no_count_phrase_present():
    text = "タスク名と締切をもう一度教えてください。"
    assert pure.correct_count_phrase(text, 5) == text


# ---------------------------------------------------------------------------
# 項目6: 本文3行制限 + 詳細はcontextブロックへ
# ---------------------------------------------------------------------------

def test_split_body_and_detail_moves_overflow_to_context_block():
    long_text = "1行目\n2行目\n3行目\n4行目\n5行目"
    text, blocks = agent._render_llm_text(long_text)
    assert blocks[0]["text"]["text"] == "1行目\n2行目\n3行目"
    assert blocks[1]["type"] == "context"
    assert "4行目" in blocks[1]["elements"][0]["text"]
    assert "5行目" in blocks[1]["elements"][0]["text"]


def test_short_llm_text_has_no_context_block():
    text, blocks = agent._render_llm_text("短い応答です。")
    assert len(blocks) == 1
    assert blocks[0]["type"] == "section"


# ---------------------------------------------------------------------------
# 項目4: 重複プロンプトの解消(方針A、コード側で解消)
#
# 「LLMのフィールド説明に依存する対策では、LLMが固定文の内容を知らないため
# 守りようがない」というレビュー指摘を受け、方針を変更した。以下の「定型フェーズ」
# ではresult.pm_response(LLM自由文)を一切Slackへ表示せず、固定文のみを表示する
# (LLM側の協力に一切依存しない、コード側で構造的に重複を防ぐ):
#   1. handle_task_collection: 5項目確定→開始時刻確認を促す
#   2. handle_start_time_reply: 既存ページ・過去時刻(すでに着手済みとして受理)
#   3. handle_start_time_reply: 既存ページ・未来時刻(スケジュール確定)
#   4. handle_start_time_reply: 新規タスク・過去時刻(登録+着手済み)
#   5. handle_start_time_reply: 新規タスク・未来時刻(登録+スケジュール)
# LLM自由文が引き続き使われるのは、タスク内容への指摘が必要な場面のみ
# (5項目未確定時の不足指摘、ボトルネック報告への助言、延期理由の正当性判断、
# 分解モードでの説明)。
# ---------------------------------------------------------------------------

_UNIQUE_MARKER = "UNIQUE_LLM_MARKER_ZZZ999"


def _assert_marker_absent_from_all_posts(client, marker=_UNIQUE_MARKER):
    for call in client.chat_postMessage.call_args_list:
        assert marker not in call.kwargs.get("text", ""), f"LLM自由文が定型フェーズで表示されている: {call}"
        assert marker not in str(call.kwargs.get("blocks", "")), f"LLM自由文が定型フェーズで表示されている: {call}"


def test_task_collection_ready_transition_excludes_llm_free_text(mocker):
    channel, thread_ts = agent.CHANNEL_INBOX_ID, "5001.001"
    client = _client_stub(mocker)
    result = agent.TaskExtraction(
        is_ready=True,
        task_name="資料作成", due_date="2026-09-01", priority="P1 (週内必須)",
        micro_action="x", estimated_mins=30,
        pm_response=_UNIQUE_MARKER,
    )
    mocker.patch.object(agent, "_invoke_structured", return_value=result)

    event = {
        "client_msg_id": "ev-5001", "channel": channel, "ts": "5001.002",
        "thread_ts": thread_ts, "user": "U1", "text": "資料を作る",
    }
    agent.on_message(event, client)

    _assert_marker_absent_from_all_posts(client)
    assert client.chat_postMessage.called


def _setup_awaiting_start_time(mocker, channel, thread_ts, page_id):
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "existing_page_id": page_id,
        "pending_task": {
            "task_name": "t", "due_date": _due_date_days_ahead(2), "priority": "P1 (週内必須)",
            "estimated_mins": 30, "micro_action": "x", "pm_feedback": "",
        },
        "updated_at": agent._iso_now(),
    }
    client = _client_stub(mocker)
    return client, key


def test_existing_page_past_start_confirmation_excludes_llm_free_text(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "5002.001", "page-5002"
    client, key = _setup_awaiting_start_time(mocker, channel, thread_ts, page_id)
    past = agent.datetime.now(agent.ZoneInfo(agent.TIMEZONE)) - agent.timedelta(hours=1)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=past.isoformat(), pm_response=_UNIQUE_MARKER)
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(agent.notion, "update_status", return_value=None)

    agent.handle_start_time_reply(client, channel, thread_ts, key, "1時間前から", "U1")

    _assert_marker_absent_from_all_posts(client)
    assert client.chat_postMessage.called


def test_existing_page_future_start_confirmation_excludes_llm_free_text(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "5003.001", "page-5003"
    client, key = _setup_awaiting_start_time(mocker, channel, thread_ts, page_id)
    future = agent.datetime.now(agent.ZoneInfo(agent.TIMEZONE)) + agent.timedelta(hours=2)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=future.isoformat(), pm_response=_UNIQUE_MARKER)
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(agent.notion, "update_scheduled_start", return_value=None)

    agent.handle_start_time_reply(client, channel, thread_ts, key, "2時間後から", "U1")

    _assert_marker_absent_from_all_posts(client)
    assert client.chat_postMessage.called


def test_new_task_past_start_confirmation_excludes_llm_free_text(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "5004.001", "page-5004"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "pending_task": {
            "task_name": "t", "due_date": _due_date_days_ahead(2), "priority": "P1 (週内必須)",
            "estimated_mins": 30, "micro_action": "x", "pm_feedback": "",
        },
        "updated_at": agent._iso_now(),
    }
    client = _client_stub(mocker)
    past = agent.datetime.now(agent.ZoneInfo(agent.TIMEZONE)) - agent.timedelta(hours=1)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=past.isoformat(), pm_response=_UNIQUE_MARKER)
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(agent.notion, "create_task", return_value=page_id)

    agent.handle_start_time_reply(client, channel, thread_ts, key, "1時間前から", "U1")

    _assert_marker_absent_from_all_posts(client)
    assert client.chat_postMessage.called


def test_new_task_future_start_confirmation_excludes_llm_free_text(mocker):
    channel, thread_ts, page_id = agent.CHANNEL_INBOX_ID, "5005.001", "page-5005"
    key = agent._key(channel, thread_ts)
    agent.STATE[key] = {
        "stage": "awaiting_start_time",
        "pending_task": {
            "task_name": "t", "due_date": _due_date_days_ahead(2), "priority": "P1 (週内必須)",
            "estimated_mins": 30, "micro_action": "x", "pm_feedback": "",
        },
        "updated_at": agent._iso_now(),
    }
    client = _client_stub(mocker)
    future = agent.datetime.now(agent.ZoneInfo(agent.TIMEZONE)) + agent.timedelta(hours=2)
    result = agent.StartTimeExtraction(is_confirmed=True, start_datetime=future.isoformat(), pm_response=_UNIQUE_MARKER)
    mocker.patch.object(agent, "_invoke_structured", return_value=result)
    mocker.patch.object(agent.notion, "create_task", return_value=page_id)

    agent.handle_start_time_reply(client, channel, thread_ts, key, "2時間後から", "U1")

    _assert_marker_absent_from_all_posts(client)
    assert client.chat_postMessage.called


# ---------------------------------------------------------------------------
# 全体: LLM自由文はすべてBlock Kit経由、固定文言にMarkdown崩れの種が無いこと
# ---------------------------------------------------------------------------

def test_no_llm_free_text_posted_via_raw_chat_post_message():
    """pm_response/advice.contentを直接chat_postMessageのtext=に渡している箇所が
    無い(すべて_post_llm_text/_post_warning_or_escape経由)ことをソースで確認する。"""
    direct_calls = re.findall(r"client\.chat_postMessage\([^)]*\.pm_response", AGENT_SRC)
    direct_calls += re.findall(r"client\.chat_postMessage\([^)]*advice\.content", AGENT_SRC)
    assert direct_calls == []


def test_no_hardcoded_markdown_table_syntax_in_source():
    """固定文言(コード側で書いた文字列リテラル)にMarkdownテーブルの区切り記法
    (`|---|`のような行)が紛れ込んでいないことを確認する(項目3)。"""
    assert not re.search(r'"\s*\|[-:\s|]+\|\s*"', AGENT_SRC)
    assert not re.search(r"'\s*\|[-:\s|]+\|\s*'", AGENT_SRC)


def test_no_hardcoded_double_asterisk_bold_in_source():
    """固定文言(文字列リテラル)にGitHub風の`**太字**`が紛れ込んでいないことを
    確認する(項目1)。Pythonの`**kwargs`/`**payload`等の辞書展開構文は文字列
    リテラルの外側にあるため、ast経由で文字列定数だけを対象にすることで
    誤検出しない。"""
    import ast

    tree = ast.parse(AGENT_SRC, filename="agent.py")
    bold_pattern = re.compile(r"\*\*\S.*?\S\*\*")
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if bold_pattern.search(node.value):
                offenders.append((node.lineno, node.value))
    assert offenders == [], f"GitHub風太字がハードコード文字列に含まれている: {offenders}"
