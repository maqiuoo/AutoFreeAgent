from types import SimpleNamespace

import pytest

from autofreeagent.bot import answer_text
from autofreeagent.config import Settings


class FakeModelClient:
    def __init__(self):
        self.calls = []

    async def complete(self, text, **_kwargs):
        self.calls.append(text)
        return "Reply"


def make_context(model_client):
    settings = Settings(
        telegram_bot_token="test-telegram-token",
        allowed_user_ids=frozenset({12345}),
        litellm_proxy_url="http://127.0.0.1:4000/v1",
        litellm_proxy_api_key="test-proxy-key",
        resources=(),
        failure_threshold=2,
        circuit_cooldown_seconds=60,
        usage_db_path=":memory:",
    )
    return SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": settings, "model_client": model_client}
        )
    )


def make_update(user_id, text):
    replies = []

    async def reply_text(value):
        replies.append(value)

    return (
        SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_message=SimpleNamespace(text=text, reply_text=reply_text),
        ),
        replies,
    )


@pytest.mark.asyncio
async def test_unauthorized_message_never_calls_model_or_replies():
    model_client = FakeModelClient()
    update, replies = make_update(99999, "private message")

    await answer_text(update, make_context(model_client))

    assert model_client.calls == []
    assert replies == []


@pytest.mark.asyncio
async def test_allowlisted_message_is_sent_and_answered():
    model_client = FakeModelClient()
    update, replies = make_update(12345, "Hello")

    await answer_text(update, make_context(model_client))

    assert model_client.calls == ["Hello"]
    assert replies == ["Reply"]
