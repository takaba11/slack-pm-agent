"""G-4: 非冪等な pages.create をリトライしないこと。

Notion には idempotency key が無く `pages.create` は冪等ではない。Notion 側で
ページが作られた後に 502/504 が返ると、`_call_with_retry` のリトライで実ページが
最大4個できる。返るのは最後の id だけなので、残りは Slack から辿れない孤児になる
(Status=Ready + Due Date 付きで残り、朝会・夕会・期限巡回に毎回現れるが、
カードが無いので Slack 上から完了も削除もできない)。"""
import functools

import httpx
import pytest
from notion_client.errors import APIResponseError

import notion_task_client as ntc
import pure


def _api_error(status: int, code: str = "bad_gateway") -> APIResponseError:
    return APIResponseError(
        code=code, status=status, message=f"HTTP {status}",
        headers=httpx.Headers({}), raw_body_text="{}",
    )


@functools.lru_cache(maxsize=1)
def _base_client():
    """構築コスト(httpx.Client生成で約1秒)を避けるためテスト間で使い回す。
    data_source_idを渡してコンストラクタ内の自動解決(実HTTP)も回避する。"""
    c = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    c._use_data_source_api = False
    return c


def _client(mocker):
    c = _base_client()
    c._schema_properties = lambda: {
        "Task Name": {}, "Status": {}, "Priority": {}, "Due Date": {},
        "Estimated Mins": {}, "Micro Action": {},
    }
    return c


def test_create_task_does_not_retry_on_gateway_error(mocker):
    """502は「作成されたかどうか不明」なので、リトライしてはならない。"""
    client = _client(mocker)
    create_spy = mocker.patch.object(
        client.client.pages, "create", side_effect=_api_error(502)
    )
    mocker.patch("time.sleep")  # バックオフでテストを遅くしない

    with pytest.raises(ntc.NotionTaskError):
        client.create_task(
            task_name="t", due_date="2026-09-30", priority=pure.PRIORITY_P1,
            estimated_mins=30, micro_action="x",
        )

    assert create_spy.call_count == 1, (
        f"pages.createが{create_spy.call_count}回呼ばれた。"
        "非冪等な作成をリトライすると孤児ページが最大4個できる"
    )


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_create_task_never_retries_any_retryable_status(mocker, status):
    client = _client(mocker)
    create_spy = mocker.patch.object(
        client.client.pages, "create", side_effect=_api_error(status)
    )
    mocker.patch("time.sleep")

    with pytest.raises(ntc.NotionTaskError):
        client.create_task(
            task_name="t", due_date="2026-09-30", priority=pure.PRIORITY_P1,
            estimated_mins=30, micro_action="x",
        )

    assert create_spy.call_count == 1


def test_create_task_error_keeps_retryable_code_so_it_is_queued(mocker):
    """リトライはしないが、キュー対象としての分類は維持する
    (`_write_or_queue`がpending_writesへ積み、フラッシュ側で再試行できること)。"""
    client = _client(mocker)
    mocker.patch.object(client.client.pages, "create", side_effect=_api_error(503, "service_unavailable"))
    mocker.patch("time.sleep")

    with pytest.raises(ntc.NotionTaskError) as exc:
        client.create_task(
            task_name="t", due_date="2026-09-30", priority=pure.PRIORITY_P1,
            estimated_mins=30, micro_action="x",
        )

    assert pure._classify_notion_error(exc.value) == "queue"


def test_page_updates_still_retry(mocker):
    """page_id指定の更新は冪等なので、従来どおりリトライする(回帰防止)。"""
    client = _client(mocker)
    client._schema_properties = lambda: {"Status": {}}
    update_spy = mocker.patch.object(
        client.client.pages, "update", side_effect=[_api_error(503), None]
    )
    mocker.patch("time.sleep")

    client.update_status("p1", pure.STATUS_DONE)

    assert update_spy.call_count == 2, "冪等な更新のリトライまで止めてしまっている"
