import pytest

import agent


def test_plain_json():
    assert agent.extract_json_from_text('{"a": 1, "b": "x"}') == {"a": 1, "b": "x"}


def test_fenced_json():
    text = '```json\n{"a": 1}\n```'
    assert agent.extract_json_from_text(text) == {"a": 1}


def test_fenced_json_without_language_tag():
    text = '```\n{"a": 1}\n```'
    assert agent.extract_json_from_text(text) == {"a": 1}


def test_json_with_surrounding_prose():
    text = 'ここにJSONを返します。\n{"a": 1, "b": 2}\n以上です。'
    assert agent.extract_json_from_text(text) == {"a": 1, "b": 2}


def test_json_with_brace_inside_string_literal():
    text = '前置き {"note": "contains } a brace", "n": 2} 後書き'
    assert agent.extract_json_from_text(text) == {"note": "contains } a brace", "n": 2}


def test_nested_json():
    text = '説明文 {"outer": {"inner": {"deep": 1}}, "n": 2} 終わり'
    assert agent.extract_json_from_text(text) == {"outer": {"inner": {"deep": 1}}, "n": 2}


def test_empty_string_raises():
    with pytest.raises(ValueError):
        agent.extract_json_from_text("")


def test_whitespace_only_raises():
    with pytest.raises(ValueError):
        agent.extract_json_from_text("   \n  ")


def test_no_json_present_raises():
    with pytest.raises(ValueError):
        agent.extract_json_from_text("JSONが全く含まれない文章です。")


def test_malformed_json_raises():
    with pytest.raises(ValueError):
        agent.extract_json_from_text("{not valid json at all")
