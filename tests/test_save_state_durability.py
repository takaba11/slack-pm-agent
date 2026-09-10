"""G-12: `_save_state` が fsync しておらず、tmp ファイルが漏れている。

  - `tmp_path = tmp.name` の代入が `with` ブロックの内側(`json.dump` の後)にあるため、
    `json.dump` が例外を投げると `delete=False` の一時ファイルが孤児になる。
  - `os.replace` の前に `flush()` / `os.fsync()` が無いため、docstringが主張する
    「クラッシュしてもstate.jsonが壊れない」が成立しない(OSのページキャッシュに
    残ったまま電源断すると、置き換え後のファイルが空/途中になりうる)。

実データでも `data/tmp7j_lclm2.tmp`(8/29)と `data/tmpogt47ofa.tmp`(8/20)が
どちらも完全な有効JSONの状態で残っていた(= os.replace が実行されずに漏れた証拠)。"""
import json
import os
from pathlib import Path

import pytest

import agent


def _tmp_files(directory: Path):
    return sorted(p.name for p in directory.glob("*.tmp"))


def test_save_state_writes_and_replaces(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")

    agent._save_state({"a": 1})

    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8")) == {"a": 1}
    assert _tmp_files(tmp_path) == [], "正常系でも一時ファイルが残っている"


def test_save_state_does_not_leak_tmp_file_when_serialization_fails(tmp_path, monkeypatch):
    """json.dump が失敗しても一時ファイルを残さない。"""
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")

    class _Unserializable:
        pass

    with pytest.raises(Exception):
        agent._save_state({"bad": _Unserializable()})

    assert _tmp_files(tmp_path) == [], "書き込み失敗時に一時ファイルが孤児として残っている"


def test_save_state_does_not_leak_tmp_file_when_replace_fails(tmp_path, monkeypatch, mocker):
    """os.replace が失敗しても一時ファイルを残さない。"""
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")
    mocker.patch("os.replace", side_effect=OSError("replace failed"))

    with pytest.raises(OSError):
        agent._save_state({"a": 1})

    assert _tmp_files(tmp_path) == []


def test_save_state_fsyncs_before_replace(tmp_path, monkeypatch, mocker):
    """os.replace の前に fsync していること(クラッシュ耐性の前提)。"""
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")
    order = []
    mocker.patch("os.fsync", side_effect=lambda fd: order.append("fsync"))
    real_replace = os.replace
    mocker.patch("os.replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1])

    agent._save_state({"a": 1})

    assert order == ["fsync", "replace"], f"fsyncがreplaceより前に呼ばれていない: {order}"


def test_startup_cleans_up_orphan_tmp_files(tmp_path, monkeypatch):
    """起動時に残っている *.tmp を掃除する(10日で2件漏れていた実績がある)。"""
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "tmpAAAA.tmp").write_text('{"orphan": true}', encoding="utf-8")
    (tmp_path / "tmpBBBB.tmp").write_text('{"orphan": true}', encoding="utf-8")

    agent._cleanup_orphan_state_tmp_files()

    assert _tmp_files(tmp_path) == [], "起動時に孤児の一時ファイルが掃除されていない"
    assert (tmp_path / "state.json").exists(), "state.json本体を消してはいけない"


def test_scheduler_shutdown_has_a_timeout():
    """`sched.shutdown(wait=True)` にタイムアウトが無いと、ジョブがNotion/Slack呼び出しで
    止まっている間にDockerの猶予を超えてSIGKILLされ、まさに `_save_state` の途中で
    殺される。タイムアウト付きで待つこと。"""
    import ast
    from pathlib import Path as _Path

    src = _Path(agent.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    # `_graceful_shutdown` の本体が sched.shutdown を直接呼んでいないこと
    # (呼ぶとシグナルハンドラ内で無制限にブロックする)。
    handlers = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_graceful_shutdown"
    ]
    assert handlers, "_graceful_shutdown が見つからない"
    direct = [
        n.lineno for n in ast.walk(handlers[0])
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "shutdown"
        and isinstance(n.func.value, ast.Name) and n.func.value.id == "sched"
    ]
    assert not direct, (
        f"_graceful_shutdown が sched.shutdown を直接呼んでいる(行: {direct})。"
        "タイムアウト付きヘルパ経由にすること"
    )

    # 待機はタイムアウト付きであること
    assert hasattr(agent, "_SHUTDOWN_WAIT_SECONDS"), "シャットダウン待機のタイムアウト定数が無い"
    assert 0 < agent._SHUTDOWN_WAIT_SECONDS < 30, (
        "docker-compose.yml の stop_grace_period(30s)より内側で切り上げること"
    )
