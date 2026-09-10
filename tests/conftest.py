import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
import socket


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail immediately if any test accidentally attempts real network I/O."""
    def denied(*args, **kwargs):
        raise AssertionError("Network access is forbidden in tests; mock the transport")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)

# R-1: agent.py の import 自体はSlack/Notion/AnthropicへのI/O・環境変数読み取りを一切行わない
# (それらは Settings.from_env() + configure() の中だけに集約されており、main()からしか
# 呼ばれない)。そのため tests から `import agent` してもネットワーク接続は発生しない。
import agent  # noqa: E402  (sys.path insert must happen first)


@pytest.fixture(autouse=True)
def isolate_agent_globals(tmp_path, monkeypatch):
    """configure()(実際のSlack/Notion接続を張る)は呼ばず、各テストで必要なモジュール
    グローバルだけをダミー値/モックに差し替える。実際のdata/state.jsonにも触れない。"""
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(agent, "CHANNEL_INBOX_ID", "C_INBOX_TEST")
    monkeypatch.setattr(agent, "CHANNEL_STANDUP_ID", "C_STANDUP_TEST")
    monkeypatch.setattr(agent, "CHANNEL_ALERTS_ID", "C_ALERTS_TEST")
    monkeypatch.setattr(agent, "notion", MagicMock())

    agent.STATE.clear()
    agent._SEEN_EVENT_IDS.clear()
    yield
    agent.STATE.clear()
    agent._SEEN_EVENT_IDS.clear()
