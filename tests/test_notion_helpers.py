import pytest

import notion_task_client as ntc


# ---- normalize_status ----------------------------------------------------

def test_normalize_status_valid_passthrough():
    assert ntc.normalize_status("In Progress") == ntc.STATUS_IN_PROGRESS


def test_normalize_status_alias():
    assert ntc.normalize_status("進行中") == ntc.STATUS_IN_PROGRESS
    assert ntc.normalize_status("todo") == ntc.STATUS_READY


def test_normalize_status_none_falls_back_to_ready():
    assert ntc.normalize_status(None) == ntc.STATUS_READY


def test_normalize_status_unknown_falls_back_non_strict():
    assert ntc.normalize_status("something-unknown") == ntc.STATUS_READY


def test_normalize_status_strict_raises_on_unknown():
    with pytest.raises(ntc.NotionTaskError):
        ntc.normalize_status("something-unknown", strict=True)


def test_normalize_status_strict_raises_on_empty():
    with pytest.raises(ntc.NotionTaskError):
        ntc.normalize_status(None, strict=True)


def test_normalize_status_strict_passes_valid_value():
    assert ntc.normalize_status("Done", strict=True) == ntc.STATUS_DONE


# ---- normalize_priority ---------------------------------------------------

def test_normalize_priority_valid_passthrough():
    assert ntc.normalize_priority(ntc.PRIORITY_P0) == ntc.PRIORITY_P0


def test_normalize_priority_alias():
    assert ntc.normalize_priority("high") == ntc.PRIORITY_P0
    assert ntc.normalize_priority("低") == ntc.PRIORITY_P2


def test_normalize_priority_none_falls_back_to_p1():
    assert ntc.normalize_priority(None) == ntc.PRIORITY_P1


def test_normalize_priority_unknown_falls_back_to_p1():
    assert ntc.normalize_priority("unknown-value") == ntc.PRIORITY_P1


# ---- _plain_text ------------------------------------------------------

def test_plain_text_title():
    prop = {"type": "title", "title": [{"plain_text": "hello "}, {"plain_text": "world"}]}
    assert ntc._plain_text(prop) == "hello world"


def test_plain_text_rich_text():
    prop = {"type": "rich_text", "rich_text": [{"plain_text": "abc"}]}
    assert ntc._plain_text(prop) == "abc"


def test_plain_text_select():
    prop = {"type": "select", "select": {"name": "P0 (当日必須)"}}
    assert ntc._plain_text(prop) == "P0 (当日必須)"


def test_plain_text_select_empty():
    prop = {"type": "select", "select": None}
    assert ntc._plain_text(prop) == ""


def test_plain_text_status():
    prop = {"type": "status", "status": {"name": "In Progress"}}
    assert ntc._plain_text(prop) == "In Progress"


def test_plain_text_date():
    prop = {"type": "date", "date": {"start": "2026-08-20"}}
    assert ntc._plain_text(prop) == "2026-08-20"


def test_plain_text_date_empty():
    prop = {"type": "date", "date": None}
    assert ntc._plain_text(prop) == ""


def test_plain_text_number():
    prop = {"type": "number", "number": 42}
    assert ntc._plain_text(prop) == "42"


def test_plain_text_number_none():
    prop = {"type": "number", "number": None}
    assert ntc._plain_text(prop) == ""


def test_plain_text_missing_prop():
    assert ntc._plain_text(None) == ""


def test_plain_text_unknown_type():
    assert ntc._plain_text({"type": "unknown_type"}) == ""


# ---- _safe_int --------------------------------------------------------

def test_safe_int_valid():
    assert ntc.NotionTaskClient._safe_int("42") == 42
    assert ntc.NotionTaskClient._safe_int(42) == 42


def test_safe_int_invalid_returns_none():
    assert ntc.NotionTaskClient._safe_int("abc") is None
    assert ntc.NotionTaskClient._safe_int(None) is None
