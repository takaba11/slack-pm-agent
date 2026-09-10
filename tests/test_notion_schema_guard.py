"""G-5 / G-16: スキーマ不整合を「黙って成功」にしない。

G-5: `_filter_known_properties` で書くべきプロパティが全部消えた場合、各メソッドが
     warning を出して `return`(=None)していた。None は成功と区別できないため、
     `_write_or_queue` は成功として扱う。結果、Notion 側で "Status" 列をリネームすると:
       [完了]押下 → 何も書かれない → ローカルのタイマーだけ done になり
       「✅ 完了を記録しました」＋精度レポートが出る → Notion では未完了のまま、
       しかもローカルが done なので `_validate_transition` が以後の操作を全部拒否する。
G-16: `validate_schema` はプロパティ名と select/status の選択肢名しか見ておらず、
     型を検証していない。"Status" が status 型ではなく select 型でも起動時チェックを
     通り、実行時に全ての書き込みとクエリが validation_error で落ちる。"""
import functools

import pytest

import notion_task_client as ntc
import pure


@functools.lru_cache(maxsize=1)
def _base_client():
    """NotionTaskClientの構築(httpx.Client生成)は1件あたり約1秒かかるため、
    テスト間で使い回す。data_source_idを渡してコンストラクタ内の自動解決
    (実HTTP)も回避する。"""
    c = ntc.NotionTaskClient(api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")
    c._use_data_source_api = False
    return c


def _client(schema):
    c = _base_client()
    c._schema_properties = lambda: schema
    return c


# ---------------------------------------------------------------------------
# G-5: 書くべきプロパティが1つも残らなかったら NotionTaskError
# ---------------------------------------------------------------------------

def test_update_status_raises_when_status_property_missing(mocker):
    """"Status" をリネームされた状態で完了を押しても、黙って成功しない。"""
    client = _client({"Task Name": {}})  # Status が無い
    call_spy = mocker.patch.object(client, "_call_with_retry")

    with pytest.raises(ntc.NotionTaskError):
        client.update_status("p1", pure.STATUS_DONE)

    call_spy.assert_not_called()


def test_complete_task_raises_when_status_property_missing(mocker):
    client = _client({"Task Name": {}})
    mocker.patch.object(client, "_call_with_retry")

    with pytest.raises(ntc.NotionTaskError):
        client.complete_task("p1", actual_mins=None)


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("update_status", ("p1", pure.STATUS_DONE), {}),
        ("update_due_date", ("p1", "2026-09-30"), {}),
        ("update_bottleneck", ("p1", "詰まっている"), {}),
        (
            "record_completion",
            ("p1",),
            {"start_time": "2026-08-31T09:00:00+09:00", "end_time": "2026-08-31T10:00:00+09:00",
             "actual_mins": 60, "break_mins": 0},
        ),
        ("complete_task", ("p1",), {"actual_mins": None}),
        ("update_scheduled_start", ("p1", "2026-09-30T09:00:00+09:00", "7:00-12:00"), {}),
        ("clear_schedule", ("p1",), {}),
    ],
)
def test_no_write_method_silently_succeeds_when_all_properties_filtered_out(mocker, method, args, kwargs):
    """書き込み系メソッドが「何も書かずにNoneを返す」経路を持たないこと。"""
    client = _client({"無関係な列": {}})
    mocker.patch.object(client, "_call_with_retry")

    with pytest.raises(ntc.NotionTaskError):
        getattr(client, method)(*args, **kwargs)


def test_write_rejects_partial_completion_when_a_submitted_property_is_missing(mocker):
    """Submitted measurements must not be discarded while marking the task Done.
    The new schema gate intentionally replaces the old partial-write behavior."""
    client = _client({"Status": {}, "Start Time": {}, "End Time": {}, "Actual Mins": {}})
    call_spy = mocker.patch.object(client, "_call_with_retry", return_value=None)

    with pytest.raises(ntc.NotionTaskError, match="Break Mins"):
        client.complete_task(
            "p1", start_time="2026-08-31T09:00:00+09:00", end_time="2026-08-31T10:00:00+09:00",
            actual_mins=60, break_mins=5,
        )
    call_spy.assert_not_called()


# ---------------------------------------------------------------------------
# G-16: validate_schema がプロパティの型を検証する
# ---------------------------------------------------------------------------

_FULL_SCHEMA_NAMES = [
    "Task Name", "Status", "Priority", "Due Date", "Estimated Mins", "Micro Action",
    "Bottleneck", "PM Feedback", "Start Time", "End Time", "Scheduled Start",
    "Actual Mins", "Break Mins", "Slack User", "Time Block", "Actual Source",
]

_EXPECTED_TYPES = {
    "Task Name": "title", "Status": "status", "Priority": "select", "Due Date": "date",
    "Estimated Mins": "number", "Micro Action": "rich_text", "Bottleneck": "rich_text",
    "PM Feedback": "rich_text", "Start Time": "date", "End Time": "date",
    "Scheduled Start": "date", "Actual Mins": "number", "Break Mins": "number",
    "Slack User": "rich_text", "Time Block": "select", "Actual Source": "select",
}


def _valid_schema():
    schema = {}
    for name in _FULL_SCHEMA_NAMES:
        kind = _EXPECTED_TYPES[name]
        prop = {"type": kind}
        if kind in ("select", "status"):
            if name == "Status":
                prop[kind] = {"options": [{"name": s} for s in sorted(pure.VALID_STATUSES)]}
            elif name == "Priority":
                prop[kind] = {"options": [{"name": s} for s in sorted(pure.VALID_PRIORITIES)]}
            elif name == "Actual Source":
                prop[kind] = {"options": [{"name": pure.ACTUAL_SOURCE_TIMER},
                                          {"name": pure.ACTUAL_SOURCE_SELF_REPORT}]}
            else:
                prop[kind] = {"options": [{"name": o} for o in (
                    pure.TIME_BLOCK_0_7, pure.TIME_BLOCK_7_12, pure.TIME_BLOCK_12_18, pure.TIME_BLOCK_18_24)]}
        schema[name] = prop
    return schema


def test_validate_schema_passes_on_a_correct_schema():
    issues = _client(_valid_schema()).validate_schema()
    assert issues == [], f"正しいスキーマで不一致が報告されている: {issues}"


def test_validate_schema_detects_status_property_of_wrong_type():
    """G-16の中核: "Status" が select 型だと全ての書き込み・クエリが実行時に落ちる。"""
    schema = _valid_schema()
    schema["Status"] = {"type": "select", "select": {"options": [{"name": s} for s in sorted(pure.VALID_STATUSES)]}}

    issues = _client(schema).validate_schema()

    assert any("Status" in i and "型" in i for i in issues), f"型の不一致を検出できていない: {issues}"


@pytest.mark.parametrize(
    "name,wrong_type",
    [
        ("Estimated Mins", "rich_text"),
        ("Due Date", "rich_text"),
        ("Task Name", "rich_text"),
        ("Priority", "status"),
        ("Actual Mins", "rich_text"),
        ("Scheduled Start", "rich_text"),
    ],
)
def test_validate_schema_detects_wrong_type_for_each_property(name, wrong_type):
    schema = _valid_schema()
    schema[name] = {"type": wrong_type}

    issues = _client(schema).validate_schema()

    assert any(name in i and "型" in i for i in issues), f"{name} の型不一致を検出できていない: {issues}"
