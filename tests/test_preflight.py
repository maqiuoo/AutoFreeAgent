import io
import json
import os
import sys
from datetime import UTC, datetime

import httpx
import pytest

from autofreeagent.config import Settings
from autofreeagent import admin
from autofreeagent.preflight import (
    probe_groq_api,
    probe_ollama,
    probe_proxy_models,
    probe_telegram_live_api,
    run_preflight,
)


def configure_valid_env(monkeypatch, tmp_path):
    reviewed = datetime.now(UTC).isoformat()
    monkeypatch.setenv("MODEL_BACKEND", "litellm")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-not-a-real-credential")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    monkeypatch.setenv("LITELLM_PROXY_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("LITELLM_PROXY_API_KEY", "unit-test-proxy-key")
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        json.dumps(
            [
                {
                    "source": "local-reviewed",
                    "model": "local-model",
                    "provider_domain": "provider.example.test",
                    "training_policy": "no_training",
                    "policy_verified": True,
                    "terms_url": "https://provider.example.test/terms",
                    "privacy_url": "https://provider.example.test/privacy",
                    "pricing_status": "verified_free",
                    "pricing_verified": True,
                    "policy_reviewer": "unit-test",
                    "terms_reviewed_at": reviewed,
                    "privacy_reviewed_at": reviewed,
                    "policy_evidence": "no_training_and_retention",
                }
            ]
        ),
    )
    monkeypatch.setenv(
        "AUTO_FREE_AGENT_STATE_DB", str(tmp_path / "state" / "state.sqlite3")
    )
    monkeypatch.setenv("AUTO_FREE_AGENT_TASK_ROOT", str(tmp_path / "tasks"))


def test_preflight_validates_config_without_printing_secrets(monkeypatch, tmp_path):
    configure_valid_env(monkeypatch, tmp_path)
    output = io.StringIO()

    status = run_preflight(output=output)
    rendered = output.getvalue()

    assert status == 0
    assert "PASS Configuration" in rendered
    assert "PASS Model policy" in rendered
    assert "secret values withheld" in rendered
    assert "test-token-not-a-real-credential" not in rendered
    assert "unit-test-proxy-key" not in rendered
    assert (tmp_path / "state").is_dir()
    assert (tmp_path / "tasks").is_dir()


@pytest.mark.asyncio
async def test_ollama_preflight_needs_no_cloud_key_and_detects_model(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("MODEL_BACKEND", "ollama")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "local-test-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:1b")
    monkeypatch.delenv("LITELLM_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_RESOURCES", raising=False)
    monkeypatch.setenv("AUTO_FREE_AGENT_STATE_DB", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("AUTO_FREE_AGENT_TASK_ROOT", str(tmp_path / "tasks"))
    settings = Settings.from_env()
    seen = []

    async def installed_model(request):
        seen.append(request)
        return httpx.Response(200, json={"models": [{"name": "gemma3:1b"}]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(installed_model)
    ) as client:
        ok, message = await probe_ollama(settings, client=client)
    assert ok
    assert "installed" in message
    assert str(seen[0].url) == "http://127.0.0.1:11434/api/tags"
    assert "authorization" not in seen[0].headers

    async def unavailable(_request):
        raise httpx.ConnectError("mock offline")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unavailable)
    ) as client:
        ok, message = await probe_ollama(settings, client=client)
    assert not ok
    assert "start Ollama" in message


@pytest.mark.asyncio
async def test_ollama_preflight_blocks_when_model_is_not_pulled(monkeypatch):
    monkeypatch.setenv("MODEL_BACKEND", "ollama")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "local-test-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    settings = Settings.from_env()

    async def other_model(_request):
        return httpx.Response(200, json={"models": [{"name": "other:latest"}]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(other_model)
    ) as client:
        ok, message = await probe_ollama(settings, client=client)
    assert not ok
    assert "ollama pull" in message


def test_admin_preflight_loads_explicit_protected_env_file(
    monkeypatch, tmp_path, capsys
):
    configure_valid_env(monkeypatch, tmp_path)
    keys = (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USER_IDS",
        "LITELLM_PROXY_URL",
        "LITELLM_PROXY_API_KEY",
        "LITELLM_RESOURCES",
        "AUTO_FREE_AGENT_STATE_DB",
        "AUTO_FREE_AGENT_TASK_ROOT",
    )
    env_file = tmp_path / "bot.env"
    env_lines = []
    for key in keys:
        value = os.environ[key]
        if key == "LITELLM_RESOURCES":
            value = "'" + value + "'"
        env_lines.append(f"{key}={value}")
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("LITELLM_PROXY_API_KEY", "wrong-inherited-value")
    monkeypatch.setattr(
        sys,
        "argv",
        ["autofreeagent-admin", "preflight", "--env-file", str(env_file)],
    )

    with pytest.raises(SystemExit) as exited:
        admin.main()

    captured = capsys.readouterr()
    assert exited.value.code == 0, captured.err
    rendered = captured.out
    assert "PASS Configuration" in rendered
    assert "wrong-inherited-value" not in rendered


def test_preflight_blocks_missing_required_settings_without_echoing_values(
    monkeypatch,
):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "do-not-echo-this-value")
    output = io.StringIO()

    status = run_preflight(output=output)

    assert status == 1
    assert "TELEGRAM_BOT_TOKEN must be set" in output.getvalue()
    assert "do-not-echo-this-value" not in output.getvalue()


def test_preflight_blocks_resources_without_a_verified_policy(monkeypatch, tmp_path):
    configure_valid_env(monkeypatch, tmp_path)
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        '[{"source":"unknown","model":"unknown-model"}]',
    )
    output = io.StringIO()

    status = run_preflight(output=output)

    assert status == 1
    assert "no resource has a current reviewed no-training policy" in output.getvalue()


def test_preflight_rejects_sample_secret_placeholders(monkeypatch, tmp_path):
    configure_valid_env(monkeypatch, tmp_path)
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN", "replace-with-your-telegram-bot-token"
    )
    output = io.StringIO()

    status = run_preflight(output=output)

    assert status == 1
    assert "BLOCKED Telegram token: sample placeholder is still configured" in output.getvalue()
    assert "replace-with-your-telegram-bot-token" not in output.getvalue()


@pytest.mark.asyncio
async def test_optional_proxy_probe_uses_auth_and_never_renders_response_body(
    monkeypatch, tmp_path
):
    configure_valid_env(monkeypatch, tmp_path)
    settings = Settings.from_env()
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "local-model"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ok, message = await probe_proxy_models(settings, client=client)

    assert ok
    assert "1 entries" in message
    assert str(requests[0].url) == "http://127.0.0.1:4000/v1/models"
    assert requests[0].headers["Authorization"] == "Bearer unit-test-proxy-key"

    async def wrong_aliases(_request):
        return httpx.Response(200, json={"data": [{"id": "different-model"}]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(wrong_aliases)
    ) as client:
        ok, message = await probe_proxy_models(settings, client=client)

    assert not ok
    assert "missing 1 configured alias" in message

    async def denied(_request):
        return httpx.Response(401, text="the response contains sensitive details")

    async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as client:
        ok, message = await probe_proxy_models(settings, client=client)

    assert not ok
    assert "HTTP 401" in message
    assert "sensitive details" not in message


@pytest.mark.asyncio
async def test_groq_probe_requires_key_and_never_prints_response(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    ok, message = await probe_groq_api()
    assert not ok
    assert "missing" in message

    monkeypatch.setenv("GROQ_API_KEY", "unit-test-groq-key")
    monkeypatch.setenv("GROQ_MODEL", "gpt-oss-20b")
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Groq connectivity test succeeded."}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ok, message = await probe_groq_api(client)

    assert ok
    assert "successful harmless" in message
    assert str(requests[0].url) == "https://api.groq.com/openai/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer unit-test-groq-key"
    assert "unit-test-groq-key" not in message


@pytest.mark.asyncio
async def test_telegram_live_probe_missing_key_and_mock_send(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    ok, message = await probe_telegram_live_api()
    assert not ok
    assert "missing" in message

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unit-test-bot-token")
    monkeypatch.setenv("TELEGRAM_TEST_CHAT_ID", "123456789")
    requests = []

    async def respond(request):
        requests.append(request)
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 2}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ok, message = await probe_telegram_live_api(client)

    assert ok
    assert "harmless test message" in message
    assert any("unit-test-bot-token" in str(request.url) for request in requests)
    assert "unit-test-bot-token" not in message
