"""Ordered resource routing with per-source circuit breaking and fallback."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence

from autofreeagent.config import ModelResource
from autofreeagent.data_policy import Classification, DataPolicyError, DataRouter
from autofreeagent.model_client import LiteLLMProxyClient, ModelServiceError
from autofreeagent.rate_limit import TokenBucket
from autofreeagent.usage_store import UsageStore


class ResourcePool:
    def __init__(
        self,
        resources: Sequence[ModelResource],
        proxy_client: LiteLLMProxyClient,
        usage_store: UsageStore,
        *,
        failure_threshold: int,
        circuit_cooldown_seconds: int,
        clock: Callable[[], float] = time.time,
        data_router: DataRouter | None = None,
        token_buckets: dict[str, TokenBucket] | None = None,
    ) -> None:
        if not resources:
            raise ValueError("at least one model resource is required")
        self._resources = tuple(resources)
        self._proxy_client = proxy_client
        self._usage_store = usage_store
        self._failure_threshold = failure_threshold
        self._circuit_cooldown_seconds = circuit_cooldown_seconds
        self._clock = clock
        self._data_router = data_router
        self._token_buckets = token_buckets or {}
        self._source_locks = {resource.source_id: asyncio.Lock() for resource in resources}

    async def complete(
        self,
        user_text: str,
        *,
        classification: Classification = Classification.L0_PUBLIC,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> str:
        if classification is Classification.L3_CREDENTIAL:
            raise DataPolicyError(
                "L3 credentials must never be included in model context"
            )
        if classification is Classification.L2_SENSITIVE and self._data_router is None:
            raise DataPolicyError(
                "L2-sensitive requests require a verified provider and one-time approval"
            )
        resources = self._resources
        if self._data_router is not None:
            resources = tuple(
                resource
                for resource in self._resources
                if self._data_router.eligible(resource.source_id)
            )
            if not resources:
                raise ModelServiceError(
                    "No configured model resource has a verified no-training data policy",
                    error_category="policy_blocked",
                )
            if classification is Classification.L2_SENSITIVE:
                resources = resources[:1]

        for resource in resources:
            async with self._source_locks[resource.source_id]:
                now = self._clock()
                state = self._usage_store.circuit_state(resource.source_id)
                if state.open_until is not None and state.open_until > now:
                    continue
                if self._data_router is not None:
                    self._data_router.allow_model_route(
                        resource.source_id,
                        classification,
                        approval_id=approval_id,
                        requester=requester,
                    )

                try:
                    bucket = self._token_buckets.get(resource.source_id)
                    if bucket is not None:
                        estimated_tokens = max(1, (len(user_text.encode("utf-8")) + 3) // 4 + 128)
                        await bucket.acquire(estimated_tokens)
                    response = await self._proxy_client.complete(
                        resource.model_alias, user_text
                    )
                except ModelServiceError as error:
                    self._usage_store.record_failure(
                        resource.source_id,
                        resource.model_alias,
                        error,
                        observed_at=self._clock(),
                        failure_threshold=self._failure_threshold,
                        cooldown_seconds=self._circuit_cooldown_seconds,
                    )
                    continue

                self._usage_store.record_success(
                    resource.source_id,
                    resource.model_alias,
                    response,
                    observed_at=self._clock(),
                )
                return response.content

        if resources and all(resource.local for resource in resources):
            raise ModelServiceError(
                "Local Ollama is unavailable or the configured model is not installed; "
                "start Ollama, pull the configured model, and rerun preflight",
                error_category="local_backend_unavailable",
            )
        raise ModelServiceError(
            "All configured model resources are unavailable",
            error_category="pool_unavailable",
        )
