"""G-10: state_lock を握ったまま Slack API を叩かないこと。

`_flush_pending_writes` のアラート投稿2箇所が `with state_lock():` の内側にあった
(他の Slack 投稿は全てロック外。`_check_long_breaks` が正しい形)。

Notion障害で複数エントリが同時にリトライ上限に達すると、アラート投稿ごとにSlack往復が
発生し、429やハングで最大30秒(SDK既定タイムアウト)ロックを保持する。その間に
ユーザーが[着手]を押すと `_guard_button` / `on_start` がロック待ちで停止し、
Boltの3秒ackを落としてSlackが再送する(G-11と組み合わさって二重着手になる)。"""
import ast
from pathlib import Path

import agent

_SLACK_METHODS = {
    "chat_postMessage", "chat_postEphemeral", "chat_update", "chat_delete",
    "views_open", "views_update", "reactions_add", "conversations_replies", "auth_test",
}


class _SlackUnderLockVisitor(ast.NodeVisitor):
    """`with state_lock():` の内側で Slack クライアントのメソッドを呼んでいる箇所を集める。"""

    def __init__(self):
        self.lock_depth = 0
        self.violations = []

    def visit_With(self, node):
        is_lock = any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Name)
            and item.context_expr.func.id == "state_lock"
            for item in node.items
        )
        if is_lock:
            self.lock_depth += 1
        self.generic_visit(node)
        if is_lock:
            self.lock_depth -= 1

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _SLACK_METHODS and self.lock_depth > 0:
            self.violations.append((node.lineno, func.attr))
        self.generic_visit(node)


def test_no_slack_api_call_inside_state_lock():
    tree = ast.parse(Path(agent.__file__).read_text(encoding="utf-8"), filename="agent.py")
    visitor = _SlackUnderLockVisitor()
    visitor.visit(tree)

    assert not visitor.violations, (
        "state_lockを握ったままSlack APIを呼んでいる箇所がある"
        f"(行番号, メソッド): {visitor.violations}。"
        "投稿対象はロック内で集め、投稿自体はロック解放後に行うこと"
    )


def test_visitor_actually_detects_a_violation():
    """検査自体が機能していることの確認(テストが常に緑になる事故の防止)。"""
    sample = (
        "def f(client):\n"
        "    with state_lock():\n"
        "        client.chat_postMessage(channel='C', text='x')\n"
    )
    visitor = _SlackUnderLockVisitor()
    visitor.visit(ast.parse(sample))
    assert visitor.violations == [(3, "chat_postMessage")]


def test_visitor_allows_slack_call_outside_lock():
    sample = (
        "def f(client):\n"
        "    with state_lock():\n"
        "        pass\n"
        "    client.chat_postMessage(channel='C', text='x')\n"
    )
    visitor = _SlackUnderLockVisitor()
    visitor.visit(ast.parse(sample))
    assert visitor.violations == []
