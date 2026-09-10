"""G-6: ネットワーク断がキューされずに破棄される問題。

`_classify_notion_error` は `error.code` を見て、None は "validation" に落とす。
transport 例外(httpx.ConnectError / ReadTimeout)は APIResponseError ではないので
`notion_task_client` 側の `except Exception` で code 無しの NotionTaskError に
包まれ、"validation" と誤分類される。その結果:
  登録中にネットワークが切れる → `_write_or_queue` が再送出 →
  `_clear_awaiting_on_registration_failure` が pending_task を破棄し、
  ユーザーには「Notionがデータを拒否しました」と表示。
同じ障害が HTTP 503 で来ればキューされて自動復旧するのに、最も頻度の高い形
(接続断)だけ救済されない = 書き込みキューが存在する理由が機能していない。"""
import functools

import httpx
import pytest

import notion_task_client as ntc
import pure


@functools.lru_cache(maxsize=1)
def _base_client():
    c = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    c._use_data_source_api = False
    return c


def _client(schema=None):
    c = _base_client()
    c._schema_properties = lambda: schema if schema is not None else {
        "Task Name": {}, "Status": {}, "Priority": {}, "Due Date": {},
        "Estimated Mins": {}, "Micro Action": {}, "Scheduled Start": {}, "Time Block": {},
    }
    return c


# ---------------------------------------------------------------------------
# 分類そのもの
# ---------------------------------------------------------------------------

def test_transport_error_code_is_queueable():
    err = ntc.NotionTaskError("接続できません", code=pure.TRANSPORT_NOTION_CODE)
    assert pure._classify_notion_error(err) == "queue"


def test_local_validation_errors_still_fail_fast():
    """恒久的な拒否はキューしない(既存挙動の維持)。
    transport を救済するために既定を丸ごと "queue" に倒すと、見積もり不正や
    プロパティ欠落のようなリトライしても直らないエラーまで延々と再試行される。"""
    assert pure._classify_notion_error(ntc.NotionTaskError("見積もり不正")) == "validation"
    assert pure._classify_notion_error(ntc.NotionTaskError("x", code="validation_error")) == "validation"


# ---------------------------------------------------------------------------
# 実際の呼び出し経路
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("read timed out"),
        httpx.RemoteProtocolError("peer closed connection"),
    ],
)
def test_update_status_transport_failure_is_queueable(mocker, exc):
    client = _client({"Status": {}})
    mocker.patch.object(client, "_call_with_retry", side_effect=exc)

    with pytest.raises(ntc.NotionTaskError) as raised:
        client.update_status("p1", pure.STATUS_DONE)

    assert pure._classify_notion_error(raised.value) == "queue", (
        "ネットワーク断がキュー対象に分類されていない(登録内容が破棄される)"
    )


def test_create_task_transport_failure_is_queueable(mocker):
    """登録中のネットワーク断。ここが "validation" だと pending_task ごと捨てられる。"""
    client = _client()
    mocker.patch.object(client, "_call_no_retry", side_effect=httpx.ConnectError("boom"))

    with pytest.raises(ntc.NotionTaskError) as raised:
        client.create_task(
            task_name="t", due_date="2026-09-30", priority=pure.PRIORITY_P1,
            estimated_mins=30, micro_action="x",
        )

    assert pure._classify_notion_error(raised.value) == "queue"


def test_transport_error_message_keeps_original_exception_type(mocker):
    """原因例外の型を保持する(ログだけで原因を特定できるように)。"""
    client = _client({"Status": {}})
    mocker.patch.object(client, "_call_with_retry", side_effect=httpx.ReadTimeout("read timed out"))

    with pytest.raises(ntc.NotionTaskError) as raised:
        client.update_status("p1", pure.STATUS_DONE)

    assert "ReadTimeout" in str(raised.value)


def test_unexpected_non_transport_exception_still_fails_fast(mocker):
    """transport 以外の想定外例外(コードのバグ等)はキューせず即座に顕在化させる。"""
    client = _client({"Status": {}})
    mocker.patch.object(client, "_call_with_retry", side_effect=TypeError("バグ"))

    with pytest.raises(ntc.NotionTaskError) as raised:
        client.update_status("p1", pure.STATUS_DONE)

    assert pure._classify_notion_error(raised.value) == "validation"


def test_missing_property_error_is_not_queued(mocker):
    """G-5で追加したスキーマ不整合エラーは恒久的なのでキューしない。"""
    client = _client({"無関係な列": {}})

    with pytest.raises(ntc.NotionTaskError) as raised:
        client.update_status("p1", pure.STATUS_DONE)

    assert pure._classify_notion_error(raised.value) == "validation"


def test_call_with_retry_retries_transport_errors(mocker):
    """冪等な呼び出しでは transport 例外もリトライする
    (G-4で pages.create は _call_no_retry に分離済みなので、ここでの再試行は安全)。"""
    client = _client({"Status": {}})
    spy = mocker.patch.object(
        client.client.pages, "update", side_effect=[httpx.ConnectError("boom"), None]
    )
    mocker.patch("time.sleep")

    client.update_status("p1", pure.STATUS_DONE)

    assert spy.call_count == 2
