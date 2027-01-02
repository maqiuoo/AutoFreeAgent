"""Read-only discovery of zero-listed-price models from an official directory."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

DIRECTORY_URL = "https://openrouter.ai/api/v1/models"
MAX_DIRECTORY_BYTES = 2 * 1024 * 1024
MAX_CANDIDATES = 25
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}")


@dataclass(frozen=True)
class FreeModelCandidate:
    model_id: str
    name: str
    directory_price: str
    provider: str = "OpenRouter public directory"
    requires_account_or_key: bool = True
    data_policy: str = "unverified"
    routeable: bool = False


class DiscoveryError(RuntimeError):
    """A safe, user-facing public-catalog discovery error."""


async def discover_zero_price_candidates(
    client: httpx.AsyncClient | None = None,
) -> list[FreeModelCandidate]:
    if client is None:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as http_client:
            payload = await _fetch_directory(http_client)
    else:
        payload = await _fetch_directory(client)
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise DiscoveryError("Official directory returned an unsupported model-list format")

    candidates: list[FreeModelCandidate] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        name = entry.get("name")
        pricing = entry.get("pricing")
        if (
            not isinstance(model_id, str)
            or not _MODEL_ID.fullmatch(model_id)
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(pricing, dict)
            or not _is_zero_price(pricing.get("prompt"))
            or not _is_zero_price(pricing.get("completion"))
        ):
            continue
        safe_name = "".join(
            character for character in name.strip()[:120] if character.isprintable()
        ).replace("|", "\\|")
        candidates.append(
            FreeModelCandidate(
                model_id=model_id,
                name=safe_name,
                directory_price="listed as zero; may change",
            )
        )
        if len(candidates) >= MAX_CANDIDATES:
            break
    return candidates


async def _fetch_directory(client: httpx.AsyncClient) -> object:
    chunks: list[bytes] = []
    size = 0
    try:
        async with client.stream(
            "GET",
            DIRECTORY_URL,
            timeout=10.0,
            follow_redirects=False,
            headers={"Accept": "application/json"},
        ) as response:
            if response.status_code != 200:
                raise DiscoveryError(
                    f"Official model directory returned HTTP {response.status_code}"
                )
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_DIRECTORY_BYTES:
                    raise DiscoveryError("Official model directory response exceeded size limit")
                chunks.append(chunk)
    except DiscoveryError:
        raise
    except httpx.HTTPError:
        raise DiscoveryError(
            "Could not reach the official public model directory; no prompt or credentials were sent"
        ) from None
    try:
        return json.loads(b"".join(chunks))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DiscoveryError("Official model directory returned invalid JSON") from None


def _is_zero_price(value: object) -> bool:
    if not isinstance(value, (str, int, float)):
        return False
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return False
    return price.is_finite() and price == 0
