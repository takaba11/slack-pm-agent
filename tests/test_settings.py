"""設定不足時の安全な起動前エラーを検証する。"""

import agent


REQUIRED_ENV_NAMES = (
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "ANTHROPIC_API_KEY",
    "NOTION_API_KEY",
    "NOTION_DATABASE_ID",
    "CHANNEL_INBOX_ID",
    "CHANNEL_STANDUP_ID",
    "CHANNEL_ALERTS_ID",
)


def test_settings_from_env_lists_all_missing_required_keys(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in REQUIRED_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    try:
        agent.Settings.from_env()
    except agent.SettingsError as exc:
        message = str(exc)
    else:  # pragma: no cover - assertion message is clearer than pytest.raises here
        raise AssertionError("必須設定が欠落しているのにSettingsErrorが発生しなかった")

    assert ".env.example" in message
    for name in REQUIRED_ENV_NAMES:
        assert name in message


def test_settings_from_env_accepts_required_keys_and_defaults(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for index, name in enumerate(REQUIRED_ENV_NAMES):
        monkeypatch.setenv(name, f"value-{index}")

    settings = agent.Settings.from_env()

    assert settings.slack_bot_token == "value-0"
    assert settings.notion_data_source_id is None
    assert settings.state_dir == "/app/data"
    assert settings.notification_level == "standard"
