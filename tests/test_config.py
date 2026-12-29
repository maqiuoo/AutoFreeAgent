import json
from datetime import UTC, datetime, timedelta

import pytest

from autofreeagent.config import ConfigurationError, Settings


def set_valid_environment(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-telegram-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "12345, 67890,12345")
    monkeypatch.setenv("LITELLM_PROXY_API_KEY", "test-proxy-key")
    monkeypatch.setenv("LITELLM_PROXY_URL", "https://proxy.example.test/v1/")
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        '[{"source":"resource-a","model":"stage1-a"},'
        '{"source":"resource-b","model":"stage1-b"}]',
    )


def test_settings_parse_and_normalize_environment(monkeypatch):
    set_valid_environment(monkeypatch)

    settings = Settings.from_env()

    assert settings.allowed_user_ids == frozenset({12345, 67890})
    assert settings.litellm_proxy_url == "https://proxy.example.test/v1"
    assert settings.resources[0].source_id == "resource-a"
    assert settings.resources[1].model_alias == "stage1-b"
    assert settings.failure_threshold == 2
    assert settings.circuit_cooldown_seconds == 60


def test_verified_provider_requires_recent_policy_attestation(monkeypatch):
    set_valid_environment(monkeypatch)
    reviewed = datetime.now(UTC).isoformat()
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        json.dumps(
            [
                {
                    "source": "reviewed",
                    "model": "reviewed-model",
                    "training_policy": "no_training",
                    "policy_verified": True,
                    "provider_domain": "provider.example.test",
                    "terms_url": "https://provider.example.test/terms",
                    "privacy_url": "https://provider.example.test/privacy",
                    "policy_reviewer": "operator",
                    "terms_reviewed_at": reviewed,
                    "privacy_reviewed_at": reviewed,
                    "policy_evidence": "no_training_and_retention",
                }
            ]
        ),
    )
    settings = Settings.from_env()
    assert settings.resources[0].policy_reviewer == "operator"

    stale = (datetime.now(UTC) - timedelta(days=366)).isoformat()
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        json.dumps(
            [
                {
                    "source": "reviewed",
                    "model": "reviewed-model",
                    "training_policy": "no_training",
                    "policy_verified": True,
                    "provider_domain": "provider.example.test",
                    "terms_url": "https://provider.example.test/terms",
                    "privacy_url": "https://provider.example.test/privacy",
                    "policy_reviewer": "operator",
                    "terms_reviewed_at": stale,
                    "privacy_reviewed_at": reviewed,
                    "policy_evidence": "no_training_and_retention",
                }
            ]
        ),
    )
    with pytest.raises(ConfigurationError, match="within one year"):
        Settings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TELEGRAM_ALLOWED_USER_IDS", "123, nope"),
        ("TELEGRAM_ALLOWED_USER_IDS", "0,-1"),
        ("LITELLM_PROXY_URL", "https://user:password@example.test/v1"),
        ("LITELLM_PROXY_URL", "http://proxy.example.test/v1"),
        ("LITELLM_RESOURCES", "not-json"),
        ("LITELLM_RESOURCES", '[{"source":"resource-a","model":"same"},'
         '{"source":"resource-b","model":"same"}]'),
        ("LITELLM_FAILURE_THRESHOLD", "0"),
    ],
)
def test_invalid_configuration_fails_explicitly(monkeypatch, name, value):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigurationError):
        Settings.from_env()
