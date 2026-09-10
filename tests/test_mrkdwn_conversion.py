"""G-13 / G-14: Markdown→Slack mrkdwn 変換とメッセージ分割の欠陥。

G-13:
  - フェンス(```)の内側まで変換され、コードブロック内の `# コメント` が
    `*コメント*` に化ける(ユーザーがコピペするコマンドにアスタリスクが混入する)
  - `_HEADER_MD_RE = r"^#{1,6}\\s*(.+)$"` の `\\s*` が改行を食い、`#` だけの行が
    次の行を吸収して1行消える
  - `#4 の件` のような issue 番号参照が見出しと誤認される
  - `[text](url)` が未変換のまま(Slackは `<url|text>` 形式が必要)

G-14:
  - `split_body_and_detail` がコードフェンスの途中で切り、body側に閉じない ``` が残る
  - detail に長さ上限が無く、Slackのcontextブロック要素上限(3000字)を超えると
    `chat_postMessage` が invalid_blocks を投げ、`_post_llm_text` に例外処理が
    無いためユーザーには何も返らない(サイレント無反応)
"""
import agent
import pure


# ---------------------------------------------------------------------------
# G-13: コードブロックを壊さない
# ---------------------------------------------------------------------------

def test_code_fence_content_is_not_converted():
    raw = "```bash\n# deploy to prod\ngit push --force\n```"
    converted = pure.to_slack_mrkdwn(raw)
    assert "# deploy to prod" in converted, f"フェンス内のコメントが変換されている: {converted!r}"
    assert "*deploy to prod*" not in converted


def test_bold_inside_code_fence_is_preserved():
    raw = "```python\nx = a ** b\n```"
    assert "a ** b" in pure.to_slack_mrkdwn(raw)


def test_table_like_line_inside_code_fence_is_preserved():
    raw = "```\n| col1 | col2 |\n|------|------|\n```"
    converted = pure.to_slack_mrkdwn(raw)
    assert "| col1 | col2 |" in converted, "フェンス内の表記法が箇条書きに変換されている"


def test_conversion_still_applies_outside_fences():
    """回帰防止: フェンスの外側は従来どおり変換する。"""
    raw = "**確定**\n```\n# raw\n```\n**次**"
    converted = pure.to_slack_mrkdwn(raw)
    assert "*確定*" in converted and "*次*" in converted
    assert "**" not in converted.replace("# raw", "")
    assert "# raw" in converted


# ---------------------------------------------------------------------------
# G-13: 見出し記法が行を吸収しない / issue番号を誤変換しない
# ---------------------------------------------------------------------------

def test_lone_hash_does_not_absorb_the_next_line():
    raw = "#\n次の行\n三行目"
    converted = pure.to_slack_mrkdwn(raw)
    assert converted.count("\n") == raw.count("\n"), f"行が消えている: {converted!r}"
    assert "次の行" in converted and "三行目" in converted


def test_issue_number_reference_is_not_treated_as_heading():
    raw = "#4 の件は明日対応します"
    converted = pure.to_slack_mrkdwn(raw)
    assert converted == raw, f"issue番号参照が見出しとして変換された: {converted!r}"


def test_heading_with_space_is_still_converted():
    """回帰防止: 正しい見出し記法(#の後に空白)は従来どおり変換する。"""
    assert pure.to_slack_mrkdwn("# 見出し") == "*見出し*"
    assert pure.to_slack_mrkdwn("### 小見出し") == "*小見出し*"


# ---------------------------------------------------------------------------
# G-13: リンク記法
# ---------------------------------------------------------------------------

def test_markdown_link_is_converted_to_slack_format():
    converted = pure.to_slack_mrkdwn("[見積もり根拠](https://example.com/a) を参照")
    assert "<https://example.com/a|見積もり根拠>" in converted
    assert "](" not in converted


def test_link_inside_code_fence_is_not_converted():
    raw = "```\n[text](https://example.com)\n```"
    assert "[text](https://example.com)" in pure.to_slack_mrkdwn(raw)


# ---------------------------------------------------------------------------
# G-14: 構造の途中で切らない / 長さ上限
# ---------------------------------------------------------------------------

def test_split_does_not_cut_inside_a_code_fence():
    raw = "1行目\n2行目\n```\nコード1\nコード2\n```"
    body, detail = pure.split_body_and_detail(raw, max_lines=3)

    assert body.count("```") % 2 == 0, f"body側に閉じないフェンスが残っている: {body!r}"
    if detail:
        assert detail.count("```") % 2 == 0, f"detail側のフェンスが壊れている: {detail!r}"


def test_detail_is_truncated_to_slack_context_limit():
    raw = "1行目\n2行目\n3行目\n" + "\n".join(f"詳細{i}" * 50 for i in range(200))
    _body, detail = pure.split_body_and_detail(raw, max_lines=3)

    assert detail is not None
    assert len(detail) <= pure.SLACK_CONTEXT_TEXT_MAX_CHARS, (
        f"detailが{pure.SLACK_CONTEXT_TEXT_MAX_CHARS}字を超えている({len(detail)}字)。"
        "Slackがinvalid_blocksを返し、ユーザーには何も表示されない"
    )


def test_render_llm_text_context_block_within_limit():
    raw = "1行目\n2行目\n3行目\n" + "x" * 10000
    _text, blocks = agent._render_llm_text(raw)
    context_blocks = [b for b in blocks if b["type"] == "context"]
    for b in context_blocks:
        assert len(b["elements"][0]["text"]) <= pure.SLACK_CONTEXT_TEXT_MAX_CHARS


def test_post_llm_text_falls_back_to_plain_text_on_invalid_blocks(mocker):
    """Block Kit送信が失敗しても無反応にしない(サイレント無反応の防止)。"""
    from slack_sdk.errors import SlackApiError

    client = mocker.MagicMock()
    calls = {"n": 0}

    def _post(**kwargs):
        calls["n"] += 1
        if kwargs.get("blocks"):
            raise SlackApiError("invalid_blocks", response={"error": "invalid_blocks"})
        return {"ts": "1.1"}

    client.chat_postMessage.side_effect = _post

    agent._post_llm_text(client, "C1", "1.1", "本文\n2行目\n3行目\n4行目")

    assert calls["n"] >= 2, "Block Kit送信の失敗後にフォールバック投稿がされていない"
    last = client.chat_postMessage.call_args
    assert not last.kwargs.get("blocks"), "フォールバックはプレーンテキストで投稿すること"
    assert last.kwargs.get("text")
