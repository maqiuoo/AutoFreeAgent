import json

import httpx
import pytest

from autofreeagent.provider_discovery import (
    DIRECTORY_URL,
    DiscoveryError,
    discover_zero_price_candidates,
)


@pytest.mark.asyncio
async def test_discovery_lists_zero_price_candidates_without_marking_policy_verified():
    seen = []
    directory = {
        "data": [
            {
                "id": "sample/model:free",
                "name": "Free sample",
                "pricing": {"prompt": "0", "completion": "0"},
            },
            {
                "id": "paid/model",
                "name": "Paid sample",
                "pricing": {"prompt": "0.000001", "completion": "0"},
            },
            {
                "id": "missing-policy/model",
                "name": "Policy not supplied",
                "pricing": {"prompt": 0, "completion": 0},
            },
        ]
    }

    async def respond(request):
        seen.append(request)
        return httpx.Response(200, json=directory)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        candidates = await discover_zero_price_candidates(client)

    assert [item.model_id for item in candidates] == ["sample/model:free", "missing-policy/model"]
    assert all(item.data_policy == "unverified" for item in candidates)
    assert all(item.requires_account_or_key and not item.routeable for item in candidates)
    assert str(seen[0].url) == DIRECTORY_URL
    assert "authorization" not in seen[0].headers
    assert seen[0].content == b""


@pytest.mark.asyncio
async def test_discovery_does_not_follow_redirects():
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.example/data"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(DiscoveryError, match="HTTP 302"):
            await discover_zero_price_candidates(client)

    assert len(requests) == 1
    assert requests[0].url.host == "openrouter.ai"


@pytest.mark.asyncio
async def test_discovery_rejects_oversized_directory_response():
    async def respond(_request):
        return httpx.Response(200, content=json.dumps({"data": []}) + " " * (2 * 1024 * 1024))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(DiscoveryError, match="size limit"):
            await discover_zero_price_candidates(client)
